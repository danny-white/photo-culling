# Picked mirror and Find in Lightroom (DAN-427)

## What it does

**Mirror.** Adobe sync only takes regular collections, so the Smart Picked smart collection (`pick == 1`)
was copied by hand into the regular **Picked** collection (the one synced to Lightroom on the phone).
AI Cull Sync 2.6.0 does that copy: it adds photos that are in Smart Picked to Picked and takes photos
that left Smart Picked out of Picked. Nothing else.

- Menu: **Library → Plug-in Extras → Mirror Picked now…** (once, on request) and **Automatic Picked
  mirror…** (turns the loop on or off, off by default, remembered across restarts).
- It runs at the end of each round of the [automatic sync](README.md#automatic-sync-280) (every 5 minutes,
  first 60 s after Lightroom loads), so new picks are in it. It has its own on/off setting: it runs whether
  the automatic sync is on, paused or off (the default). It waits while an import, a publish or another sync has Lightroom,
  never opens a dialog, and gives up after 10 s if Lightroom is busy with your own edit.
- It uses the existing collections by name (`Smart Picked`, `Picked`, searched in every set). It never
  creates, renames or deletes a collection, and does nothing if either is missing, ambiguous, or the
  wrong kind (Smart Picked must be smart, Picked regular).
- `removePhotos` takes a photo out of the album only. The RAW, its flags, ratings and edits stay in
  the catalog, and Adobe sync removes the photo from that album on the phone, not from your cloud
  library.
- Guards: if Smart Picked is empty while Picked is not (a catalog still loading), or more than 25 photos
  and a quarter of Picked would leave, the automatic run adds but holds the removals and says so in
  the log note; **Mirror Picked now** asks you.
- Repeat runs are free: equal collections write nothing.
- The plug-in's only start-up file is `Init.lua`, which queues that one loop and returns at once.

After each run it writes `lr-index.tsv` to the inbox (only if Passport is already mounted; it never
mounts anything). The PC reads it so the app can say where a photo stands. Format, `#lr-index v1`:
`#generated <unix time>`, `#mirror <n>+ <n>-`, then one row per photo in Smart Picked or Picked (virtual
copies included): `folder, file, capture time, pick, rating, virtual, copy name, <inSmart><inPicked>`.

**Find in Lightroom.** `GET /m/api/find-in-lightroom?id=<photo>` or `?name=<published jpg>&date=<day>`
(`review/find_in_lightroom.py`). Practice and the Highlights viewer get a "Find in Lightroom" action
that shows the name to search (copy button), what Classic last reported, why the editable photo may not
be on the phone and what to do. Read only, nothing is picked, imported or deleted.

Identity: `id` is exact. A published file (`20250118-DSC03308-Edit.jpg`) matches a library file by
day and file stem (then by stem without `-Edit`/`-2` style suffixes); two candidates, for example a
RAW+JPEG pair, is `ambiguous` and the app asks which. A file renamed in Lightroom cannot be matched
by name: if exactly one file in the folder has the same capture second it is offered as a hint,
never as the match. Virtual copies share a file name; the original's state is reported with the
copies counted.

What is and is not observable (the SDK has no sync status):

| Shown | Source |
|---|---|
| in catalog / not in catalog | the whole-catalog read-back that a manual Sync leaves, and the automatic sync every six hours (`lr_state`) |
| pick, rating | `lr-index.tsv` (live), else that read-back |
| in Smart Picked, in regular Picked | `lr-index.tsv` |
| age of the answer; stale after 20 min | `#generated` in `lr-index.tsv` (a Mac that is off looks stale) |
| **reached Lightroom on the phone** | **not observable**: always `cloud: unconfirmed` |

The search text is the file name without extension. Whether Lightroom on the iPhone finds a photo by
that name has to be confirmed by hand (below); the app never promises a link to the photo.

## Friedl's Smart-Collection Sync plug-in: evaluated, not adopted

Read from https://regex.info/blog/lightroom-goodies/smart-collection-sync (16 Dec 2026; the
installation and registration pages were not read):

- Classic only; latest release 20220125.19 (January 2022), no later one listed, and the page's newest
  explicit support is Lr11. Not shown to work with the current Classic (this catalog is v13).
- It makes its **own companion regular collection per smart collection** ("next to" the smart one or in
  a set you choose). The page describes no way to point it at an existing collection. Using it
  would mean a new companion beside the existing synced Picked, and moving the sync from Picked to
  the companion, which is a second cloud album, with a risk of duplicate or removed cloud albums.
- Automatic sync is not free after the trial: donationware, registration through PayPal (minimum 1 cent)
  and a new code after each major Lightroom upgrade. The page gives six and eight weeks for the trial
  in different places. In one-way mode changes made on the phone to the companion are overwritten.
- Needs a manual first Sync for each new smart collection.

Decision: the existing Picked is already the synced collection and has to stay that way (no duplicate
cloud assets, no photos leaving the phone), the plug-in cannot target it, and it adds registration and
a stale dependency. So the mirror is a ~200-line addition to the AI Cull plug-in (`Mirror.lua`) using
only `LrCollection:getPhotos/addPhotos/removePhotos`. If Danny would still like Friedl's plug-in, trial
it in a scratch catalog first; it was not installed or run.

## Danny steps

Nothing here has run in Lightroom. All of this needs the Mac.

1. **Back up** the catalog (quit Classic and let it back up, or copy the `.lrcat`).
2. **Scratch-catalog test first.** File → New Catalog. Import one small shoot from Passport. Make
   a smart collection `Smart Picked` (Pick Flag is Flagged) and a regular `Picked`. Install the
   2.6.0 plug-in over the old one (quit, replace `AICull.lrplugin`, reopen; accept the catalog
   update if asked). Then:
   - Pick three photos. **Mirror Picked now…** says `3 added, 0 removed`. Picked holds three.
   - Run it again: `already matches`. Unpick one: `0 added, 1 removed`; the photo is still in the catalog
     with its edits.
   - **Automatic Picked mirror…** → Turn on. Pick a photo, wait about 6 minutes (first run is at 60 s,
     then every 5 min): it appears in Picked without touching a menu. Quit and reopen Classic: the
     loop starts again by itself (check after 6 minutes), the start-up is not slower.
   - With Passport unmounted the mirror still works; the dialog says Culling Bay was not told.
3. **Real catalog**: repeat step 2's first bullet with one real photo, then turn the automatic mirror on.
   Picked already holds ~2,000 photos; the first run should say `0 added, 0 removed` if the manual
   copy was current (a few adds are normal). If it plans a large removal, it asks or holds it
   instead of acting; read that message before accepting.
4. **Phone**: pick a new photo in Classic. After the mirror and Adobe sync it should be in Albums →
   Picked in Lightroom on the iPhone. Edit it there and give it ★3+; it comes back to Classic with the
   edit and rating; the existing 3+ publish service takes it and **Publish** refreshes the gallery.
5. **Search syntax**: in Lightroom on the iPhone, search for a file name like `DSC03308` (no
   extension) from the search icon in Albums or All Photos. Record whether it finds the photo, whether the
   date/time is also usable, and tell Claude; the app sets `syntax_verified: false` until then.
6. Install the new build on the phone: open a Practice challenge and a Highlights photo and tap
   **Find in Lightroom**. Check the name, the status wording and the copy and Open Lightroom buttons
   (Open Lightroom only launches the app).

## Rollback

- Turn the automatic mirror off (**Automatic Picked mirror… → Turn off**), or put the 2.5.0 plug-in
  back. Picked keeps its current photos; nothing is lost.
- `lr-index.tsv` in the inbox can be deleted; the PC then says "Lightroom hasn't reported" and falls
  back to the sync read-back. The PC's cache tables `lr_index`, `lr_index_meta` can be dropped.
- Server: removing the route and `review/find_in_lightroom.py` changes nothing else; the app's sheet
  then shows the file-name search only.

## Limitations

- Only the file name search is offered; Lightroom for iOS has no link to a photo.
- Cloud availability is never confirmed (membership of Picked is shown instead, labelled as such).
- "Mac offline" and "Lightroom closed" look the same: an old index.
- The mirror depends on Smart Picked meaning "picked". If its rule is changed the mirror follows it.
- Photos removed from Picked disappear from the phone's album on the next Adobe sync; their edits stay
  in Classic.
- The index is written only when Passport is mounted on the Mac.
