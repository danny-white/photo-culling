# AI Cull Sync 2.4.4 for Lightroom Classic

Syncs AI captions and keywords, phone culls, and named people from Culling Bay on demand via
**Library → Plug-in Extras → Sync with Culling Bay…** (no startup hook, no background polling,
and no NAS mounting inside Lightroom).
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
3. Mounting Passport is handled outside Lightroom (on the Mac via the home-network
   `com.danny.mount-passport` LaunchAgent, or manually in Finder via **Go → Connect to Server**).
   Lightroom starts normally whether Passport is mounted, unmounted, or unreachable. When you run
   **Sync with Culling Bay…**, the plug-in checks `/sbin/mount` and probes the NAS SMB port with
   a 2-second timeout before reading `/Volumes/Passport/AICullInbox`, reporting a clear message
   if Passport isn't connected or the NAS isn't responding.

The PC's [ingest watcher](../ops/watch_ingest.sh) adds AI rows to `pending.tsv` through the
read-write inbox mount. Culling Bay writes `cull-decisions.tsv` and `people.tsv` there.

## Sync

- Sync is strictly manual: choose **Library → Plug-in Extras → Sync with Culling Bay…**. The
  plug-in does not run at launch, poll in the background, or attempt to mount network shares.
  When run by hand, it reports an unavailable inbox, an unreachable NAS, an empty queue, or
  skipped files.
- The question counts the waiting phone culls, photos with AI data, and photos with People
  changes. **Apply** syncs them together. **Not now** leaves the catalog and waiting inputs alone. Frame Auto still runs.
- After a complete sync, the plug-in writes the whole catalog's flags and ratings to
  `applied/<time>-catalog.tsv`. The receipt, when needed, records phone outcomes and any
  captions left as yours. When People keywords change, the receipt includes a People summary.
  Version 2.4.2 publishes both reports by renaming a completed temporary file and includes the
  send version in phone outcomes so Culling Bay can confirm the exact decision. After upgrading
  from an older plug-in, run another sync to confirm any versioned sends that are still queued.
- The plug-in archives `pending.tsv` and `cull-decisions.tsv` under `applied/`. AI rows whose
  photos are missing from Lightroom go into `pending-waiting.tsv`. The next check reads both
  AI files, with `pending.tsv` taking precedence for duplicate rows. Unmatched phone culls
  still appear as `missing` in the receipt.
- Files with the wrong header or malformed AI rows are skipped. Their names appear in the
  question or in the menu's status message.

## Frame Auto

Create a smart collection named exactly **Frame Auto**, in the Collections panel. For the frame's
unedited picks, use **Collection starts with Picked**, **Capture Date in the last 2 years**, and
**Has Adjustments is false**. The collection can live inside a collection set. The plug-in searches
catalog collections only.

Every reachable **Sync with Culling Bay…** exports the collection's current membership, including
when you choose **Not now** or nothing is waiting. The export reads the catalog without changing it.
The status reports a missing collection and leaves any prior list in place.

`frame-auto.tsv` goes next to `pending.tsv`. Its first line is `#frame-auto v1`. Each following line
has a path relative to `/Volumes/Passport/`, one tab, and local capture time as
`YYYY-MM-DDTHH:MM:SS`. The file is UTF-8, sorted by relative path, and replaced only when the bytes
change. An empty collection writes just the header. Virtual copies, photos outside Passport and
photos without a capture or fallback date are skipped and counted.

The PC renderer reads this list for the picture frame. See the [manual Mac check](TESTING.md#frame-auto-244)
before pointing the frame at the resulting album.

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
([`SyncAICull.lua`](AICull.lrplugin/SyncAICull.lua)).
Lightroom runs Lua 5.1, and so do the tests:

```bash
lua5.1 lightroom-plugin/tests/test_cullcore.lua   # the rules
lua5.1 lightroom-plugin/tests/test_sync.lua       # the manual menu sync and NAS/mount checks, on a fake SDK
```

[`TESTING.md`](TESTING.md) has the 2.4 scratch-catalog checklist for Lightroom and Passport
on the Mac. `review/tests/test_round_trip.py` exercises the server-to-plug-in round trip on
the fake SDK.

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
