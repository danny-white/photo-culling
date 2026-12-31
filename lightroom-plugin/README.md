# AI Cull Sync 2.9.0 for Lightroom Classic

Brings AI captions and keywords, phone culls, named people and finished HDR and panorama merges from
Culling Bay into Lightroom on demand via **Library → Plug-in Extras → Sync with Culling Bay…**, or by
itself every five minutes while Lightroom is open ([automatic sync](#automatic-sync-280), off by
default). It never mounts the NAS and never holds up Lightroom's start. The Smart Picked to Picked
mirror is described in [MIRROR.md](MIRROR.md).

The plug-in tracks the metadata it writes in [hidden catalog fields](AICull.lrplugin/AICullMetadata.lua).

| Field | Owner |
|---|---|
| color label | **you** — the plugin never sets one (v2.2: you stripped them all on 2026-10-11); `photo_cull` exports none |
| `Stars-N`, `Cull-*`, `Scene-*`, tag keywords | **AI** — set by this plugin |
| Caption: the AI sentence | **AI** — replaced only while it is exactly what the plugin wrote |
| Caption: a first line `Burst reject · kept DSC05015` | **phone** — added and removed by the plugin |
| Caption: a first line `Merged into DSC05040-HDR.dng`, and `Cull > Merged source` | **phone** — on the source RAWs of a merge you kept. Since 2.7.2 they are saved unflagged instead of rejected |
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
3. Mounting Passport is handled outside Lightroom (on the Mac via the home-network
   `com.danny.mount-passport` LaunchAgent, or manually in Finder via **Go → Connect to Server**).
   Lightroom starts normally whether Passport is mounted, unmounted, or unreachable. Before every
   sync the plug-in checks `/sbin/mount` and probes the NAS SMB port with
   a 2-second timeout before reading `/Volumes/Passport/AICullInbox`, reporting a clear message
   if Passport isn't connected or the NAS isn't responding.

The PC's [ingest watcher](../ops/watch_ingest.sh) adds AI rows to `pending.tsv` through the
read-write inbox mount. Culling Bay writes `cull-decisions.tsv`, `lightroom-add.tsv` and
`people.tsv` there.

## Sync

- **Library → Plug-in Extras → Sync with Culling Bay…** goes through the whole catalog (about 70
  seconds). It reports an unavailable inbox, an unreachable NAS, an empty queue, or skipped files.
- The question counts the waiting phone culls, photos with AI data, and photos with People
  changes. **Apply** syncs them together. **Not now** leaves the catalog and inbox files alone.
- Since 2.7.1, a sent pick, reject or star rating can add an original in place from
  `/Volumes/Passport/Pictures/<year>/<shoot>/<file>`. Lightroom adds picks first and matches
  existing entries by shoot folder and filename, ignoring case across catalog locations.
  The Apply dialog shows the number of originals to add and an estimate of 5.6 seconds per
  photo. Flags, ratings, waiting AI metadata and People names apply in the same run.
- Since 2.9.0, **Add to Lightroom** in Culling Bay adds a day's missing photos the same way, whatever their
  flag: the server lists them in `lightroom-add.tsv` (`#cull-add v1`, then shoot folder and filename). They
  come in unflagged unless a sent decision for them is waiting too. One that Lightroom refuses, or that is no
  longer on the NAS, gets an `add_failed` line in the receipt and is not tried again until it is asked for
  again; when the NAS drops, the rest stay in the file for the next sync.
- After a complete sync, the plug-in writes the flags and ratings of the photos it went through to
  `applied/<time>-catalog.tsv`. The receipt, when needed, records phone outcomes and any
  captions left as yours. When People keywords change, the receipt includes a People summary.
  Version 2.4.2 publishes both reports by renaming a completed temporary file and includes the
  send version in phone outcomes so Culling Bay can confirm the exact decision. After upgrading
  from an older plug-in, run another sync to confirm any versioned sends that are still queued.
- The plug-in archives processed rows under `applied/`. A phone row whose original is absent
  appears as `missing` in the receipt. Failed adds stay in `cull-decisions.tsv` with their send
  versions so the next sync can retry them. If the NAS drops, catalog changes already made are
  kept and inbox files can be retried when it returns. A newer Send during sync is preserved
  by checking the inbox snapshot before replacing or removing it.
- AI rows for photos still absent from Lightroom go into `pending-waiting.tsv`. The next check
  reads both AI files, with `pending.tsv` taking precedence for duplicate rows. After recording
  the culls, Lightroom builds Smart Previews for the added originals, then standard previews for
  those and for imported merges, skipping rejects. The SDK has no call for standard previews, so
  the plug-in asks for a 1024 px thumbnail, which makes Lightroom build the full standard size.
  Preview problems are reported in the completion notes.
- Files with the wrong header or malformed AI rows are skipped. Their names appear in the
  question or in the menu's status message.

## Automatic sync (2.8.0)

**Off by default.** It is switched on in the Photo Workflow agent on the Mac, not here: see
[its README](https://github.com/danny-white/photo-workflow#automatic-lightroom-sync-dan-486). While it is
off the agent keeps no token file, so the loop below only does step 4, every sync is a full one, and no
record of synced shoots is kept. The rest of this section is about when it is on.

[`Auto.lua`](AICull.lrplugin/Auto.lua) runs one loop: first a minute after Lightroom opens, then every
five minutes. Each round:

1. Asks the [Photo Workflow agent](https://github.com/danny-white/photo-workflow) on this Mac
   (`POST http://127.0.0.1:18793/internal/auto-begin`) whether it may run. The agent says no while an SD
   import, a publish, a photo sync or another culling import is running, while Danny has paused it, or
   while a different catalog is open. No agent, no automatic sync.
2. Runs a **quick sync**, without dialogs. While it runs, the agent holds other jobs back.
3. Every six hours, writes every photo's flag and rating to `applied/<time>-catalog.tsv`, so that what
   you flag in Lightroom itself reaches Culling Bay. This only reads the catalog.
4. Runs the Picked mirror, if that is on.

A quick sync looks only at the shoots with something new: waiting phone culls, photos asked for, new AI rows, changed
People rows, new merges, and shoots that had rows for photos Lightroom did not have yet and have gained
photos since. It compares against `~/Library/Application Support/AI Cull Sync/synced.tsv`, the record of
the last complete sync. Without that record, with another catalog's record, or with a caption repair
waiting, it does the full pass instead. More than 40 originals to add from the NAS still need an approval,
from the dashboard's import button; photos asked for in Culling Bay don't count towards the 40. The rules for each photo are the same in both.

What only the menu's full pass does:

- puts back a People keyword you removed by hand from a photo Culling Bay still names someone in;
- updates a photo you removed from the catalog and then added again.

Each sync that changes something adds its steps to Lightroom's undo history, as the menu does.

Lightroom keeps a plug-in's code loaded until it restarts or you choose **Reload Plug-in**. The plug-in
therefore tells the agent the version it is running (`Core.VERSION`), and Photo Workflow warns when that
is older than the one installed. `Info.lua` must carry the same number.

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
smart collection, **Burst rejects, similar kept**, gathers rejects that carry the keyword, and
**Merge sources** the RAWs behind the merges you kept (2.7.2), so you can redo a merge. They have no
flag, so they stay out of Smart Picked and *Delete Rejected Photos* never takes them.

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
([`SyncAICull.lua`](AICull.lrplugin/SyncAICull.lua)).
Lightroom runs Lua 5.1, and so do the tests:

```bash
lua5.1 lightroom-plugin/tests/test_cullcore.lua   # the rules
lua5.1 lightroom-plugin/tests/test_sync.lua       # the manual menu sync and NAS/mount checks, on a fake SDK
lua5.1 lightroom-plugin/tests/test_remote.lua     # the remote URL trigger, its events and JSON
lua5.1 lightroom-plugin/tests/test_add_photos.lua # add-in-place, retries, approval and previews
lua5.1 lightroom-plugin/tests/test_quick.lua      # a quick sync leaves the catalog as a full one would
lua5.1 lightroom-plugin/tests/test_auto.lua       # start-up and the automatic loop
```

[`TESTING.md`](TESTING.md) has the scratch-catalog checklists for Lightroom and Passport
on the Mac. `review/tests/test_round_trip.py` exercises the server-to-plug-in round trip on
the fake SDK.

## Remote sync from the Photo Workflow dashboard (2.5.0)

Version 2.5.0 registers a `lightroom://` URL handler so the Photo Workflow dashboard can start a
sync. Pressing the dashboard button makes a local Mac agent run `open <url>`:

```
lightroom://com.dannywhite.photocull.aicull/sync?job_id=<id>&token=<token>&port=<port>&catalog=<url-encoded absolute catalog path>
```

`&quick=1` makes it a [quick sync](#automatic-sync-280) while the automatic sync is switched on, and does
nothing otherwise. The URL never mounts shares and never writes to the catalog database directly. The
actions are `sync` and `mirror`; anything else is logged and, if a token was sent, reported as `failed`.

- **No token:** the same flow as Library > Plug-in Extras > Sync with Culling Bay… (with dialogs).
- **With a token:** the same matching, metadata rules, receipts, waiting file, archiving and
  catalog write-back run without dialogs. For more than 40 NAS additions, the plug-in reports
  the count and estimate before making changes. The dashboard reruns the sync with
  `&approve=<count>`. If more originals now qualify, it asks again. Events are POSTed as JSON to
  `http://127.0.0.1:<port>/internal/plugin-event` (port 1024 to 65535, default 18793) with the headers
  `Content-Type: application/json` and `X-Plugin-Token: <token>`. The token is never logged. The
  Lightroom progress bar still shows.

Events, each with `job_id` and `event`, in order:

| Event | When | Fields |
|---|---|---|
| `busy` | a sync check is already running (terminal) | `error` |
| `failed` | `catalog` given and a different catalog is open (nothing is read); the inbox is unreachable; a Lua error; or Cancel in the progress bar | `error`, and `catalog_path`, or `processed` and `total` on cancel |
| `accepted` | the busy and catalog checks passed | `catalog_path`, `version` |
| `nothing` | nothing is waiting (terminal) | `catalog_path`, `message`, `missing_repairs`, `skipped_inbox_files` |
| `approval_required` | NAS additions exceed the current limit (terminal) | `catalog_path`, `photos_to_add`, `estimated_seconds`, `summary` |
| `ack` | where the menu flow would ask Apply? | `catalog_path`, `total`, `phone_culls`, `ai_photos`, `people_photos`, `caption_repairs`, `new_merges`, `photos_to_add`, `skipped_inbox_files` |
| `progress` | during NAS planning, registration, metadata writes and previews | NAS and preview phases send their own processed and total counts. Metadata progress sends `processed`, `total`, `ai_applied`, `phone_applied`, `people_photos_changed`. |
| `completed` | instead of the final dialog | Includes `quick`, `photos_added`, `phone_rows_for_retry`, `imported_merges`, the metadata counts, `unmatched_phone_rows`, `waiting_ai_rows`, `receipt`, `catalog_rows_sent`, `summary` and `notes`. |

Install or update on the Mac: quit Lightroom (or use File > Plug-in Manager > Reload Plug-in),
then copy `AICull.lrplugin` over `~/Pictures/Lightroom/plugins/AICull.lrplugin`. Lightroom
registers the URL handler when it loads the plug-in, so Lightroom must be running with the plug-in
enabled for the URL to do anything.

## AI Semantic Search

**Library → Plug-in Extras → AI Semantic Search…** — type a description ("dog running on the
beach"), and it finds photos by *meaning*, not filename/keyword matching. Under the hood: the
Linux box embeds every photo's AI caption/tags/scene into a vector (`photo_cull.py embed`), and
this command sends your query to `review/server.py`'s `/api/semantic_search`, which embeds it the
same way and does a cosine-similarity nearest-neighbor search.

Results land in a collection named **AI Search Results**, ranked best match first — if it doesn't
look ranked, right-click the grid → **Sort → Custom Order**.

Semantic Search reaches the review server over Tailscale. If the PC's Tailscale address
changes, update `TAILSCALE_URL` near the top of `SemanticSearch.lua`. If the plug-in cannot
connect, check that Tailscale is connected on the Mac and the review server is running on
the PC. Older plug-in copies try their saved LAN address first, then use Tailscale. The
sync command still reads the SMB-mounted TSV files.

## Troubleshooting

- If a photo has no matching row, check that the file name and its parent folder name match
  the inbox data. The plug-in uses the photo's path in the catalog.
- If Passport is unavailable or the NAS isn't responding, reconnect Passport on the home network
  (or in Finder via **Go → Connect to Server**) and run **Sync with Culling Bay…** again.
