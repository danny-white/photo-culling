# Culling Bay API, as the iPhone app uses it

The native app (`ios/`) is a front end over the same `/m/api` routes as the web pages in
`static/m`, People included (`people.js`). This file lists the routes and fields the app depends on. `review/tests/test_mobile_api.py`
(`test_contract_*`) fails if one of these shapes changes, so change both together.

Base URL: `http://100.82.57.4:8000` (Tailscale; plain HTTP, allowed in the app's Info.plist).
Writes need the header `X-Culling-Bay: 1` and a JSON body.

**Caching.** JSON GETs carry an `ETag` and `Cache-Control: no-cache`. Send `If-None-Match` and
a `304` comes back with no body when nothing changed. Pictures (`/m/api/img`) are
cacheable for a day (`max-age=86400`) and support `If-Modified-Since`.

**Compression.** A JSON `200` of 1 KB or more is gzipped when the request says
`Accept-Encoding: gzip` (URLSession sends it and decodes the body itself): `Content-Encoding: gzip`,
`Vary: Accept-Encoding`, and the `ETag` becomes weak (`W/"..."`) because the compressed body is a
different representation. Send back whatever `ETag` came; it matches either way, so the `304` works
as before. Pictures, crops and downloads are never compressed.

**Timing.** Every response has a `Server-Timing` header (`total;dur=12.3, full_decode;dur=...`,
facts as `cache;desc="hit"`). The app can report its own measurements to `POST /m/api/perf`
(see `review/perf.py`). The server tells the app's lines from the web pages' by the User-Agent
URLSession sends (`CullingBay/<build> CFNetwork/...`): its timing lines get `app: "ios"`, and
its reports are logged as `device: "iphone"`, `app: "ios"`.

`?` after a type means it can be `null`.

## Days

`GET /m/api/days` → `{days: [Day]}`, newest first.

| Field | Type | Meaning |
|---|---|---|
| `day` | string | Library-relative folder, e.g. `2026/2026-10-01`. The id used in other routes. |
| `folder` | string | Last path part, e.g. `2026-10-01` |
| `date` | string? | ISO date, null for an undated folder |
| `frames` | int | Photos, counting bracket and pano partners |
| `stacks` | int | Stacks (a burst or bracket is one) |
| `thumbs` | [int] | Up to 3 photo ids for the day's row |
| `last_ts` | number | Latest capture time, epoch seconds |
| `place` | string? | The town most photos were near, lower case, `town, region, country` |
| `places` | [string] | Up to 4 towns |
| `gps_frames` | int | Photos with GPS |
| `summary` | string? | One-line summary of the day |
| `decided`, `sent`, `landed`, `conflicts`, `lr_done` | int | Cull progress (Cull tab) |
| `finished` | bool | Day finished in the cull |
| `open_stacks` | int? | For a day with decisions that is not finished: its stacks that still have no decision (the rule the apps use for a finished day, counted over the days list's stacks); else null. Older servers omit it. |
| `open_merges` | int? | For a day with merges: how many of its merges (HDRs and panoramas) are in stacks with no decision, by the same rule as `open_stacks`. Also given for a day only culled in Lightroom, which has no `open_stacks`, and for a finished day, since merges can arrive after it: there the app lists the day as having those merges left. `open_stacks` still counts them; the app says "22 new merges" when `open_merges` is all of what is left, and gives both counts for a mix. Null for a day with no merge; older servers omit it. |
| `not_in_lightroom` | int? | How many of the day's photos Lightroom doesn't have, by the plug-in's catalog reports and the decisions that landed since. A RAW and its JPEG, a renamed half (`X-2.NEF` beside `X.jpg`) and an exact copy count as one photo, and any of them in Lightroom is enough. Rejected photos count like any other; a file deleted from the NAS doesn't. Null before the first report; older servers omit it. The app shows "10 not in Lightroom" and a filter. |
| `adding_to_lightroom` | int | How many of those were asked for with `POST /m/api/day/<day>/lightroom` and are waiting for the plug-in |
| `lightroom_error` | string? | Why Lightroom couldn't add one that was asked for |
| `unsent` | int | Decisions available to send to Lightroom: drafts, photos missing from the last sync, and deliveries with no receipt after three hours. |
| `sent_at` | string? | When the day was last sent to Lightroom |

A stack with a merge (the merged DNG first, then its source RAWs) whose merge has no decision, beside a source you
picked or rated in Lightroom and did not pick on the phone, counts as open in `open_stacks`, `open_merges` and
`lr_done`, and in the Undo's count: the app asks Keep RAW, Use merge or Keep both (DAN-542). Panoramas are
attached to their stack in this list too, as in `GET /m/api/day/<day>`, so `stacks` counts them once.

## Gallery

All three return photos in display order, plus the query's facts. `?best=1` keeps only photos
picked or rated 3★+ (Lightroom or phone) and not rejected. `?bursts=1` (the default) keeps one
photo per stack; `bursts=0` returns every frame. That one photo is the stack's merge when it has one, even when a
search matched only a source RAW; otherwise the best match in a search and the sharpest frame on a day. With
`best=1` it is a frame that passes Best, so a burst whose pick is not its sharpest frame still shows.
A RAW that is in its folder twice is one photo, with any `bursts`: the copy Lightroom has.

- `GET /m/api/gallery/search?q=<text>` → `{query, total, signals, notes, photos: [Photo]}`
  (best match first; `total` counts every match before Best and bursts; at most 600 ranked)
- `GET /m/api/gallery/like/<id>` → `{total, signals, notes, photos: [Photo]}` (most similar first; 404 for an unknown id)
- `GET /m/api/gallery/day/<day>` → `{day, date?, summary?, photos: [Photo]}` (time order; 404 for an unknown day)
- `GET /m/api/gallery/day/<day>?stack=<id>` → the same body with only the frames of the stack photo `id` is in: its
  merge first, then the frames in shot order (404 when the photo is not in that day). The viewer's strip uses it.
  `best` and `bursts` are ignored.

`signals` lists what matched: `words`, `captions`, `pictures`, `dates`, `people`. `notes` are sentences to
show when part of search is unavailable.

**People in a search.** `gallery/search` finds the people named in Culling Bay (see People below). A query
naming one or more of them (case does not matter) returns the photos they are all in: `alex smith`, or `alex`
when no other person has the first name Alex, or `alex sam` for the photos both are in. Whole names are looked
for first, then first names; the names are taken out of the query and what is left narrows to their photos.
With nothing else left (or only words like "photos of"), the answer is those photos, newest first, narrowed by
any dates in the query (`alex 2026-01`), with `signals: ["people"]` (and `"dates"` when dates were used). With
words left (`alex birthday`) the usual word, caption and picture matching runs among those photos only, and
`signals` is `"people"` plus what matched. A name no one has, or one two people share, is searched as an
ordinary word. `search` (days) and `like` do not look at names.

Photo:

| Field | Type | Meaning |
|---|---|---|
| `id` | int | Photo id for every picture route |
| `day` | string | Its day id |
| `date` | string? | ISO date |
| `ts` | number? | Capture time, epoch seconds of the camera's wall clock (show it in local time) |
| `file` | string | File name, e.g. `DSC05040.ARW`. Not unique: camera numbers wrap. |
| `bytes` | int? | Size of the original file |
| `camera`, `lens` | string? | |
| `caption` | string? | Machine caption (useful for search context; not always right) |
| `place` | string? | Nearest town, as in Day |
| `stars` | int | 0–5, the higher of Lightroom and phone |
| `picked`, `rejected` | bool | Lightroom or phone flag |
| `raw` | bool | The original is a RAW (ARW, NEF, CR2, CR3, DNG, ...) |
| `stack` | `{count, merged}?` | The stack this photo stands for: how many frames `?stack=<id>` lists (a merge counts as one) and `merged`, `hdr`, `pano` or null. Null for a photo on its own, and wherever every frame is listed (`bursts=0`). Older servers omit it. |

## People

Faces are found in every photo's preview (`photo_cull.py faces`), grouped by who they look like across the whole
library (`photo_cull.py faces-group`, which the ingest watcher runs after each shoot), and named in the app.
Danny's answers are the only thing stored; who is in which photo is worked out from them each time, so a
regrouping never undoes a correction. The design and the measurements behind the thresholds are in
`review/PEOPLE.md`.

A **face** is one detected face in one photo: its `id` is stable. A **group** is faces that look alike and
nobody has named; its `key` is its smallest face id, which stays put while that face stays in it. A **person**
has a name, the faces Danny confirmed and the faces the server filed under them.

Every face is in exactly one state, its `how`:

| `how` | Meaning |
|---|---|
| `confirmed` | Danny said so: named it, added it, answered "Is this ...?" with yes, or moved it there |
| `auto` | The server filed it: it sits in a group where 2/3 or more of the confirmed faces are that person, or it is 0.55+ alike to their confirmed faces and 0.10 clear of the next person. Never when Danny said it is not them. |
| `none` | Nobody's yet: a member of an unnamed group, or a suggestion (`Is this <name>?`: 0.40 to 0.55 alike) |

Faces Danny marked **Not a face** are hidden everywhere.

Until the first `faces-group` run, and on a database with no faces, `GET /people` is `200` with empty lists.
Everything is rebuilt when a grouping run finishes (looked for every 30 s at most); faces found since do not
show until the next run.

### Reads

- `GET /m/api/people` → `{people: [Person], groups: [Group], faces_checked, photos_ok}`. `people` has the
  named people, most photos first. `groups` has the unnamed groups worth naming: 3 or more faces nobody has
  claimed (a suggested face is not claimed), the groups with a good (sharp, surely-a-face) face on the most days
  first (friends and family above a one-day crowd), then most good faces, at most 300. A group that is
  probably not a person (under 2 good unclaimed faces, or a mean very like that of the library's low-confidence
  faces, which are mostly wheels, the backs of heads and blur) is left out, though its faces stay unclaimed and
  `people/group/<key>` still opens it. `faces_checked` is the number of photos checked for faces
  and `photos_ok` the number of photos in the library, so the app can say "faces found in N of M photos".
- `GET /m/api/people/<id>` → `{id, name, total, photos: [Photo]}`, newest first (404 for an unknown person).
  `?best=1` and `?bursts=` work as in Gallery; `total` counts the person's photos before them.
- `GET /m/api/people/group/<key>` → `{key, total, photos: [Photo]}`, newest first, for the group's unclaimed
  faces; the same flags (404 for an unknown group, `total: 0` for one with nothing left).
- `GET /m/api/people/<id>/faces?offset=0&limit=100` → `{total, faces: [{id, photo, how}]}` for the fix screen
  (`limit` 1 to 500, default 100; `400` for anything else). The faces the server filed itself come first, the
  least sure first (the likeliest mistakes), then the confirmed ones, newest photo first. `how` is `auto` or `confirmed`.
- `GET /m/api/people/<id>/suggestions` → `{faces: [{id, photo, sim}], groups: [Group]}`: up to 60 faces that
  may be this person, most alike first (`sim` is 0.40 to 0.55), and the unnamed groups whose `maybe` is them.
- `GET /m/api/people/<id>/doubts` → `{faces: [{id, photo, sim}], groups: []}`: for "Maybe not <name>?", up to 60
  of the faces the server filed under this person with `sim` under 0.55 (filed only because their group is the
  person's), least sure first. The same shape as `suggestions`, with no groups. Answer with `review`: yes confirms
  the face, no takes the person off it; either way it leaves this list.
- `GET /m/api/photo/<id>/faces` → `{faces: [PhotoFace]}`, left to right; `404` for an unknown photo.
- `GET /m/api/face/<id>?s=small|large` → a square JPEG of the face, 160 or 480 px (default `small`). It is cut
  from the photo's 1616 px picture (the same file as `img?s=view`, made if missing; it never starts the RAW's
  full decode), with the box enlarged by 30%. Cacheable for a day like `img`: `ETag`, `Last-Modified`,
  `max-age=86400`. `404` for an unknown face, `415` for a photo that won't decode.

Person:

| Field | Type | Meaning |
|---|---|---|
| `id` | int | Person id, in every people route |
| `name` | string | As given, trimmed; 1 to 80 characters. No two people share a name, case aside. |
| `photos` | int | Photos with at least one face of theirs (confirmed or auto) |
| `faces` | int | Their faces, confirmed and auto |
| `cover` | int? | A face id for their picture: the one Danny chose, else the best confirmed face. `null` only when they have no faces left. |
| `suggestions` | int | Faces that may be them, for "Review N suggestions" |
| `doubts` | int | Faces filed as them that the server is least sure of, for "Maybe not <name>?" (see `doubts`) |

Group:

| Field | Type | Meaning |
|---|---|---|
| `key` | int | Group id, in `group` of the writes and in `people/group/<key>` |
| `faces`, `photos` | int | Unclaimed faces in the group, and the photos they are in |
| `days` | int | How many different shoot folders they are from |
| `cover` | int | Face id of its best face |
| `maybe` | `{id, name}` | Only when the group looks 0.40+ like a named person, for "Is this Alex?". Absent otherwise. |

PhotoFace:

| Field | Type | Meaning |
|---|---|---|
| `id` | int | Face id |
| `box` | [number] | `[x0, y0, x1, y1]` as fractions (0 to 1) of the upright photo |
| `how` | string | As above |
| `person` | `{id, name}` | Only when `how` is `confirmed` or `auto` |
| `suggestion` | `{id, name}` | Only for a `none` face that may be that person |

### Writes

The same rules as Cull's writes (header, JSON object body). Unknown person, group or face ids are `404 {error}`;
a bad body is `400 {error}` (a name that is not 1 to 80 characters after trimming, a `faces` that is not a list of
ints, a missing field); a name that is taken is `409 {error, person}` with the existing Person, so the app can
offer "Add to <name>?". A write that fails changes nothing. Unless said otherwise, a write answers with the
changed Person.

`group` is a group key; naming or adding a group takes the faces in it nobody has claimed yet (the ones the
app shows), never ones already filed under someone else.

- `POST /m/api/people` `{name, group?, faces?}` → `201` with the new Person. At least one of `group` and
  `faces`, naming a face at least; each is a confirmed face (`named`).
- `POST /m/api/people/<id>` `{name?, cover?}` → rename and/or choose the cover face (`cover: null` goes back to
  the best confirmed face; `400` for a face that is not theirs; `409` for a taken name).
- `POST /m/api/people/<id>/add` `{group?, faces?}` → these faces are this person (`added`); a "not this person"
  on them is taken back. A face already someone else's becomes theirs.
- `POST /m/api/people/<id>/merge` `{into}` → all that was said about this person becomes `into`'s and this person
  is deleted; answers with `into`'s Person. Their "not" answers come too, except for a face that is `into`'s.
  `400` when `into` is the person itself.
- `POST /m/api/people/<id>/review` `{yes: [faces], no: [faces]}` → the answers to "Is this ...?": yes is a
  confirmed face, no means never suggest it for them again. A face in both lists is `400`.
- `POST /m/api/people/<id>/delete` → `{ok: true}`. Their confirmed and "not" answers are deleted; the faces
  go back to their groups.
- `POST /m/api/faces` `{faces: [ids], action, person?}` → fix faces. Instead of `faces` (or as well), `group: key`
  names an unnamed group's unclaimed faces: the "No" to "Is this Alex?" on a group. `action` is:
  - `not`: these faces are not `person` (the "Not Alex" of Manage faces): no longer theirs, never suggested for
    them again. Answers with `person`'s Person.
  - `move`: they are `person` (`moved`). Answers with `person`'s Person.
  - `ignore`: not a face, or a stranger: hidden everywhere. Answers `{ok: true}`.
- `POST /m/api/people/group/<key>/hide` → `{ok: true}`: hides the group's unclaimed faces like `ignore`.

### Find in Lightroom (DAN-427)

`GET /m/api/find-in-lightroom?id=<photo id>` or `?name=<published file>&date=<YYYY-MM-DD>`. Read only; it
never asks the Mac. `id` is exact; a published name (`20250118-DSC03308-Edit.jpg`) matches a library file
by day and file stem.

| Field | Meaning |
|---|---|
| `match` | `exact`, `base-stem`, `ambiguous` (see `candidates`, never guessed) or `unmatched` |
| `photo` | `{id, folder, file, date, captured}`, null unless matched |
| `status` | `in_picked`, `picked_not_mirrored`, `picked_mirror_unknown`, `unpicked_pending_removal`, `not_picked`, `rejected`, `not_imported`, `ambiguous`, `unmatched`, `unknown` |
| `next_steps` | action codes in order: `use_cull`, `reconcile`, `import`, `check_sync`, `open_mac`, `identify_manually` |
| `lightroom` | `{catalog: in/absent/unknown, pick, rating, capture, in_smart, in_picked, virtual_copies[], source, seen_at}` |
| `freshness` | `{state: fresh/stale/unknown, generated_at, age_s}` of the plug-in's `lr-index.tsv` (stale after 20 min, kept as last known) |
| `query` | `{text, file, date, time, syntax_verified}`: search Lightroom for `text` (file name, no extension) |
| `hint` | a file with the same capture second when this one is not in Classic (a possible rename), never a match |
| `cloud` | always `unconfirmed`: Classic cannot say whether the photo reached Lightroom on the phone |

400 when neither `id` nor `name` is given. See `lightroom-plugin/MIRROR.md`.

### Lightroom: `people.tsv`

Named people reach Lightroom Classic as `People > <name>` keywords through the AI Cull plugin (2.3.0 and later).
The server writes the file `people.tsv` in the inbox (`AICullInbox/`, next to `pending.tsv` and
`cull-decisions.tsv`); it is not a route. Nothing is written when the server runs without the feed (the tests).

```
#people v1
2026-10-01<TAB>DSC05036.ARW<TAB>Alex|Sam
2026-10-01<TAB>DSC05037.ARW<TAB>
```

- One row per photo: shoot folder name, file name, the names in it joined by `|`. Rows are in folder and file order
  and the names alphabetical (case aside). Folder and file are what `pending.tsv` and `cull-decisions.tsv` use, so
  the plugin matches all three the same way.
- A photo's names are the people with a confirmed or an auto face in it. Suggestions ("Is this Alex?") don't count.
- `|` in a name becomes `/`, and tab, CR and LF become a space, as `write_plugin_data` does for keywords.
- The first line, `#people v1`, is how the plugin tells this file from the other two. The plugin's parsers skip `#` lines.
- Rows cover every photo that has ever been written with a name: `people_lr(path)` in `annotations.db` remembers them
  and never forgets. A photo whose last person was taken off (or whose person was deleted) keeps its row with an
  empty names field, which is how the plugin knows to remove the keyword it added.
- The whole state is written every time, never a change list.
- It is written 10 s after the last change (`people.FEED_DEBOUNCE_S`), on a timer thread: after a label write
  (naming, renaming, adding, merging, review, delete, not/move/ignore, hiding a group) and after the index is
  rebuilt for a new grouping run, since new faces are filed under named people on their own. It is also written once
  at server start, which covers a wiped inbox.
- Written to `people.tsv.tmp` in the same directory and renamed over `people.tsv`, so the plugin never reads half a
  file. When the inbox isn't mounted (the check Send uses) nothing is written and a line is logged; the photos named
  so far are still remembered, and the next change or restart writes the file.
- The plugin never moves or deletes `people.tsv`: it is the current state, and applying it again changes nothing.

## Practice

The challenge list is hand-maintained in `trial_out/mobile/practice.json`. Its `path` is resolved
against `images.path` on each list refresh and is never returned to the phone. Challenges keep the
file's order; entries whose photo is no longer in the library are omitted and counted in `missing`.
The file is re-read when its modification time changes. A missing file means an empty list; an
invalid file returns `{challenges: [], error}` without exposing file contents or paths.

- `GET /m/api/practice` → `{challenges: [PracticeChallenge], missing}`
- `POST /m/api/practice/<cid>` → `{ok, id, status, note, updated_at, downloaded_at, done_at}`
  (writes need `X-Culling-Bay: 1` and JSON; 400 for invalid fields, 404 for an unknown challenge)

PracticeChallenge contains the challenge file's fields other than `path`, plus:

| Field | Type | Meaning |
|---|---|---|
| `id` | string | Stable challenge key used by the write route |
| `title` | string | Short challenge name |
| `mode` | string | `phone` or `mac` |
| `minutes` | int | Approximate time budget |
| `tools` | [string] | Allowed Lightroom tools |
| `aim`, `why` | string | Desired result and why the photo suits it |
| `hints` | [string]? | Optional editing suggestions |
| `level` | string | `easy`, `medium`, or `hard` |
| `picked_by`, `added` | string | Challenge attribution and date |
| `photo` | Photo | Gallery photo fields used for previews and original download |
| `status` | string | `todo`, `downloaded`, `done`, or `skipped`; no row means `todo` |
| `note` | string | Danny's note, up to 2000 characters |
| `updated_at` | string? | Last state update time |
| `downloaded_at`, `done_at` | string? | First download and completion times |
| `needs_desktop` | bool | Always present, `false` when the file omits it. The full challenge needs Lightroom Classic (Calibration, Enhance, ...), which Lightroom on the phone lacks. Show a **Needs Desktop** tag |
| `desktop_reason` | string? | One line saying which tool needs the desktop; `null` when absent |
| `companion_of` | string? | Id of the Needs Desktop challenge this is the on-the-go version of. `null` when the file has none **or the parent is not in this answer** (its photo is missing), so it then stands alone |
| `companions` | [string] | Ids, in file order, of the challenges in this answer whose `companion_of` is this id; usually empty |
| `lightroom` | object? | Absent when nobody has checked. Whether the photo is already in Lightroom on the phone, read **once** from Lightroom Classic's catalog when the challenge was written (nothing keeps it current): `albums` [string] are the synced albums it is in, smallest first (`[]` = not on the phone); `find_in` string? is the album to look in (the smallest), `null` when `albums` is empty; `captured` string? is Lightroom's capture time (local, no zone; it can be a day off Culling Bay's for photos whose time was shifted in Classic); `edited` bool says Classic already has edits on it; `checked` is the date of the check. With albums, show where to find it and that edits made there change the photo in Classic, and keep the download behind a tap; without, offer the download |

A Needs Desktop challenge and its companions are the same photo, each with its own status and note.
A *group* is a challenge without `companion_of` plus its companions, in file order. Place a group in
Waiting if any member is `todo` or `downloaded`, else in Done if any is `done`, else in Skipped, so a
pair stays together. `mode` stays informational (`mac` for the desktop version, `phone` for the companion).

The three new fields are optional in `practice.json`. A violation makes the whole file malformed:
`needs_desktop` must be a bool and `desktop_reason` a string when present (`null` is not accepted);
`companion_of` must name another challenge in the file that has `needs_desktop: true` and no
`companion_of` of its own; a challenge with `companion_of` must not have `needs_desktop: true`.
`lightroom`, when present, must be an object with `albums` a list of strings, `find_in` one of them or `null`,
`edited` a bool, `checked` a string and `captured` a string or `null`.

POST accepts `status` and/or `note`. Setting `downloaded` records the first download time. It does
not move a `done` challenge back; moving off `done` clears `done_at`. Setting `done` preserves its
first completion time until the challenge leaves that state.

## Cull

The Cull tab works one day at a time. Everything it writes is the phone's own state in
`annotations.db`; **Send** copies unsent decisions into the inbox file the Lightroom plug-in
reads, and the plug-in's receipts move them on (see `decision.state`).

### Day

`GET /m/api/day/<day>` → `{day, folder, date?, summary?, budget, precull, stacks: [Stack], progress?}`
(404 `{error}` for an unknown day). The background Lightroom report scan updates decision
state after a receipt has stabilized.

| Field | Type | Meaning |
|---|---|---|
| `budget` | `{stacks, per_hour, hours, basis}` | The soft goal of stacks to keep (since 25 Nov 2026): a third of the day's stacks, rounded up, but no more than `per_hour` (10) per hour of shooting, a cap that is never below 5. So at least 1 for any day with photos, and 0 for none. `hours` is the shooting time (pauses over 10 min count as 10), 2 decimals. `basis` says which limit set the goal, for the note: `a third of 33 stacks`, `10 an hour for 1.2 h of shooting`, `the minimum of 5, for 11 min of shooting`, `the day’s one stack`; empty for a day with no stacks. |
| `precull` | `{scored, scored_stacks, total_stacks, flagged, cutoff, model_version, personal_model?}` | Pre-cull scoring summary (DAN-450). `scored` is true when at least half of the day's stacks (and at least 2) have LAION scores. `flagged` is the number of stacks marked `likely_reject` (lowest `cutoff` = 0.15). Missing scores never block culling. |
| `progress` | `{pass, cursor}?` | Where the last session stopped; null until the first progress save, including after Send. When present, `pass` and `cursor` are ints. |

Stack (stacks are in shot order):

| Field | Type | Meaning |
|---|---|---|
| `id` | int | Position in this response (0, 1, 2 ...). What `progress.cursor` refers to. Positions can change when photos are added. Save progress with `lead` so the cursor follows that photo's stack. |
| `kind` | string | `single`, `burst`, `bracket` or `pano`. Brackets and panoramas suggest Keep all. `pano` shows only once a pixel check has confirmed 3+ frames that slide one way: either one burst, or separate presses each within 3 s of the last (a hand-held sweep, which the camera numbers as presses), joined into one stack. |
| `lead` | int | Frame `id` to show first: the sharpest frame; a bracket's base exposure |
| `frames` | [Frame] | In shot order. A single stack has one frame. |
| `scene` | int | 0-indexed scene number in shot order (stacks within 30 s, or within 3 min with CLIP B/32 cosine ≥ 0.75). Merged panoramas are timed by their source RAWs. |
| `closest` | int? | Stack `id` of the closest look-alike shot within 10 min with CLIP B/32 cosine ≥ 0.85, or null. |
| `rank` | int? | 1-indexed descending appeal rank within the day (`1` = highest), or null if unscored. |
| `score` | number? | Combined within-day standardized score (LAION + VLM aesthetic + personal CLIP model), or null if unscored. |
| `suggested` | bool | True when `rank` is within `budget.stacks`; false if unscored. Suggestion only. |
| `likely_reject` | bool | True for the day's lowest 15% of scored stacks; false if unscored. Suggestion only. |

Frame:

| Field | Type | Meaning |
|---|---|---|
| `id` | int | Photo id for every picture route and for `decide`. A RAW with a same-name JPEG is one frame (the RAW); the JPEG rides along. A RAW that is in the folder twice (`DSC_0112-2.NEF` beside `DSC_0112.NEF`: same moment, size and picture) is one frame too: the copy Lightroom has. |
| `file` | string | File name, e.g. `DSC05040.ARW` |
| `partners` | [string] | File names that ride along (the JPEG of a RAW+JPEG pair) |
| `partner_ids` | [int] | Their photo ids, same order |
| `sharpness` | number? | Higher is sharper. Only comparable inside one burst. |
| `af` | [number]? | `[u, v]`: autofocus point as fractions of the upright frame; null when the camera did not record one |
| `badges` | [string] | Measured hints, at most one: `Blown` (over 15% pure white), `Dark` (mean brightness under 35 of 255), `Softer` (under 35% of the sharpest frame in its burst). Always empty inside a bracket. Show as given. |
| `lr` | `{pick, rating, by, stars_by}?` | What Lightroom held at the last sync that covered the photo; null if none did |
| `decision` | `{flag, stars?, note, state, outcome?, resendable?}?` | The phone's decision. Null if none. |
| `lens`, `caption`, `place` | string? | As in Photo |
| `blown_pct`, `mean_lum` | number? | Share of pure-white pixels (0 to 100), mean brightness (0 to 255) |

`lr.pick` is `1` picked, `0` unflagged, `-1` rejected. `lr.rating` is 0 to 5. `lr.by` says who set the
flag and `lr.stars_by` who set the stars: `you` (by hand in Lightroom), `phone` (the plug-in, from a Send)
or `""` (nobody). Only `you` should count as "already culled in Lightroom": the web app reads
`by == you && pick == -1` as rejected, `by == you && pick == 1` as picked, and
`stars_by == you && rating > 0` as rated.

`decision.flag` is `pick`, `reject` or `none`. `decision.stars` is 1 to 5 or null, and only a `pick`
has any. `decision.note` is `""` when empty. A `none` with the note `Merged into <file>` is a source RAW saved
with its merge: it is settled, so it is not unflagged and never leaves its stack or day open. `decision.state`:

| state | Meaning |
|---|---|
| `draft` | Saved on the phone only. Every `decide` sets it back to `draft` and clears `outcome`. |
| `queued` | Sent to the inbox. If no receipt arrives after three hours, `resendable: true` marks the decision as available to send again. |
| `landed` | The plug-in applied it. `outcome` is null or `your N kept` (Lightroom already had your own star rating, which was kept). |
| `conflict` | Your own flag in Lightroom was kept instead. `outcome` is the plug-in's text for what it kept. |
| `missing` | The photo was not in the Lightroom selection. `outcome` is `not in the Lightroom selection`. It is sent again by the next Send. |

### Search for days

Both give the days to open in the Cull tab (not photos; for photos see Gallery).

- `GET /m/api/search?q=<text>` → `{query, days: [DayMatch], photos, signals, notes}` (400 `{error: "missing q"}`;
  `q` is cut to 200 characters)
- `GET /m/api/like/<id>` → `{days: [DayMatch], photos, signals, notes}` (no `query`; 404 `{error}` for an unknown
  photo). Never includes the photo's own day. A photo that is not indexed yet gives `days: []` and a note.

`photos` is the number of matching photos (int). `signals` and `notes` are as in Gallery. At most 40 days,
best first. A query of only dates (`2026-10`, `2019`, `june 2015`) lists up to 200 days in that span, newest first, with `photos: 0`, `signals: ["dates"]` and `n: 0` on each.

DayMatch:

| Field | Type | Meaning |
|---|---|---|
| `day` | string | Day id |
| `n` | int | Matching photos in the day. `0` when the day matched by its summary or a town only, or by date only. |
| `ids` | [int] | Up to 4 matching photo ids, best first (for thumbnails) |
| `match_ids` | [int] | Up to 400 matching ids. The web app moves stacks containing one to the front of the day. |
| `why` | string | One line to show, e.g. `3 photos · “a chick in a burrow”`, `Near Greenwood`, `In the day’s summary`, or `""` (date-only) |

### Writes

Every write needs `X-Culling-Bay: 1` (`403 {error}` without it) and `Content-Type: application/json`.
A body sent without a JSON content type gets `403 {error}`. Requests over 2 MiB get `413`.
A missing, invalid, null or non-object JSON body gets `400 {error}`. `send` and `reset` accept `{}`.
Errors are `{error: string}` unless more fields are listed. A `400` means the request itself is wrong: do not retry it.
Database ids and cursors are signed 64-bit integers. Booleans do not count as ints.

**`POST /m/api/decide`**: one tap.

```
{action_id, day, label?, changes: [{id, flag, via, stars?, note?}]}
```

| Field | Meaning |
|---|---|
| `action_id` | A unique non-empty string of up to 200 characters (the web app uses time plus 12 random bytes in hex). Keep it: it is what `undo` takes. |
| `day` | Non-empty day id string; every change must be a frame of that day |
| `label` | String of up to 500 characters kept with the action; `""` if omitted or null. The web app puts the toast text, e.g. `Kept DSC05050 · 1 rejected with a note`. Nothing reads it back. |
| `changes` | List of 1 to 500 objects |
| `changes[].id` | A frame `id` (or a `partner_ids` entry). Required, an int. |
| `changes[].flag` | `pick`, `reject` or `none` (`none` takes a flag back off) |
| `changes[].via` | `card` (a decision on the card), `burst` (from the burst picker), `rescue` (a photo pulled back from the reject pile), `precull` (from the likely-rejects view) or `sweep` (the web app no longer sends it) |
| `changes[].stars` | For `pick`, an int from 1 to 5, null or omitted. For `reject` and `none` it is dropped. |
| `changes[].note` | String of up to 500 characters; `""` if omitted or null. The web app writes `Burst reject · kept DSC05050, DSC05051` on the rejected frames of a burst it kept frames of. |

→ `{ok: true}`. A change replaces whatever decision the frame had and sets it to `draft`. All changes in one
call are one action. A pick or reject on a RAW is also written for its `partners` at Send time.
Replacing a `queued` decision withdraws its inbox rows, including partners. `503 {error}` if those rows
need withdrawing but the inbox is unavailable; nothing changes.

**Replay.** If `action_id` was seen before (a retry after a dropped response, or after the action was undone) the
call does nothing and answers `{ok: true, replay: true}`. The body is not compared. Validation runs first, so a bad
body still gets 400. To decide again after an undo, use a new `action_id`.

`400` for missing or invalid fields above; an unknown frame id, or one from another day.

**`POST /m/api/undo`**: `{action_id}` → `{ok, finished, reopened, open_stacks}`. Restores the decisions from
before the action. A finished day stays finished when every stack of the day (as `GET /m/api/day/<day>` returns
them) still has a decision, on the phone or by hand in Lightroom; otherwise the flag is cleared. An undo never marks
a day finished. `finished` is the day's state afterwards, `reopened` is true when this undo cleared the flag, and
`open_stacks` is the number of stacks without a decision (null when the day was not finished, or when its stacks
could not be worked out, which also clears the flag). Older servers send only `{ok: true}`: clients treat that as
cleared. `{ok: true, replay: true, finished}` if already undone, with `finished` as it is now and nothing changed. `404` for an
unknown `action_id`. `400` if `action_id` is not a non-empty string. Applied decisions are recognized
when the background Lightroom report scan processes the receipt.
Current `queued` rows and their partners
are withdrawn. Restored `queued` decisions go back into the inbox.
`409 {error, applied}` if `applied` current decisions from this action are `landed` or `conflict`;
nothing changes. `503 {error}` if withdrawing or restoring queued rows needs an unavailable inbox;
nothing changes. Replaying an already-undone action has no side effects.

**`PUT /m/api/day/<day>/progress`**: `{pass, cursor, lead?, finished?}` → `{ok: true}`. `pass` is the int 1 or 2
(the web app always uses 2 now) and `cursor` an int (a stack `id`); anything else is `400`.
`lead`, if present and not null, must be an int frame id from this day; unknown ids and ids from another day get `400`.
The server stores that photo's library path. On the next day read, `progress.cursor` is the current position
of the stack containing that photo, including as a pair partner. If the path is absent, it falls back to the
saved integer cursor. Omitting `lead` (or sending null) clears the path and saves only the integer cursor, as older clients do.
`finished`, if present, must be a bool (`400` otherwise). `finished: true` marks the day
finished (the `finished` field in Days). A reset clears the flag; an undo clears it only if a stack is left without a decision. Sending `finished: false`
leaves it as it was. The web app saves 600 ms after the last move, and at once with `finished: true` when the last
open stack is decided. On opening a day it jumps to the stack whose `id` is `progress.cursor`.

**`POST /m/api/day/<day>/send`**: body `{}` → `{ok: true, queued, file_rows}`. Queues the day's drafts, missing
decisions, and deliveries with overdue receipts for the next Lightroom sync. Each gets a new receipt version.
`queued` is the number of decisions. `file_rows` is the number of
rows written to the inbox file, which counts pair partners too. Both are 0 when nothing was new, and that
is still `ok`. Also stamps `sent_at` on the day. `503 {error}` when the inbox share is not mounted; nothing is
sent. The web app waits for its own queued writes to land first, so the day is sent whole.

**Offline copies.** The app saving days for offline asks for pictures with `warm=0` (no decode-ahead) and
for 1:1 crops with `keep=0`. Such a crop of a RAW not already in memory is decoded for the crop's area only
(`review/region_decode.py`, ~0.35 s against ~1.4 s for the whole frame; the same colour and brightness as the full
decode), two at a time beside the decodes someone is waiting for, and nothing is kept in the server's decode
cache. A RAW the region decode can't read (not a 2x2 Bayer sensor) is decoded whole instead.

**`POST /m/api/day/<day>/lightroom`**: body `{}` → `{ok: true, photos}`. Asks the Lightroom plug-in (2.9.0 or
later) to add the day's missing photos from the NAS, whatever their flag, at its next sync: it writes
`lightroom-add.tsv` in the inbox with every photo still waiting, so asking again is safe. `photos` counts them
as `not_in_lightroom` does. 404 for an unknown day, 503 when the inbox isn't mounted.

**New photos are asked for by themselves.** Once a day's photos are processed, the server asks for each photo new
to the library in the same way, culled or not and with no limit on how many (`add_new_photos` in `mobile.py`).
It asks once per photo (`lr_offered` in annotations.db), so one taken out of Lightroom stays out. The Mac agent
holds the sync while the Mac lacks power or Ethernet.

**`POST /m/api/send`**: body `{days: [day, ...]}` → `{ok: true, queued, file_rows, days: [{day, queued}]}`.
Send for several days at once (Send all: the app's Cull tab, and the web app's Days list): the same as `day/<day>/send` for each, in one write to
the inbox file, each day stamped `sent_at`. `400 {error}` unless `days` is a non-empty list of strings; `404
{error}` naming an unknown day (nothing is sent); `503 {error}` when the inbox share is not mounted.

**`POST /m/api/day/<day>/reset`**: body `{}` → `{ok: true, cleared, withdrawn}`. Clears all the day's decisions,
progress and finished flag, and takes `queued` rows back out of the inbox file (`withdrawn` counts file rows).
`cleared` is the number of decisions removed. `409 {error, applied}` when `applied` of them are `landed` or
`conflict`: the phone can't take those back. `503 {error}` when rows are queued but the inbox is not mounted;
nothing is reset. Lightroom flags and stars are never touched.

`progress`, `send` and `reset` return `404 {error: "no such day"}` for an unknown day.
A day is known if it has library rows or retained phone decisions or progress/Send state.
This allows resetting a day whose folder vanished.

**Order.** Both clients send their writes one at a time, in order, from a queue they keep (the web app's is
in `localStorage`, shared by its tabs, with one tab sending at a time), and drop a request after a 4xx; a 5xx
or no answer (the web app gives up on a request after 15 s) is retried unchanged, which is safe because
`decide` is idempotent by `action_id` and the others are idempotent by nature. A `decide` followed by its `undo`
must not overtake each other. A `409` to an `undo` means the tap is still in force: both clients put its
decisions back and say "Not undone". The web app also puts a card back when its `decide` gets another 4xx,
and keeps a "N taps not saved" banner up until it is dismissed. It keeps only the newest queued `progress`
per day. Opening a day, both lay the queued taps for it over what `day/<day>` returned.

## Pictures

| Route | Returns |
|---|---|
| `GET /m/api/img/<id>?s=thumb` | JPEG, longest side 320 |
| `GET /m/api/img/<id>?s=view` | JPEG, longest side 1616 (a RAW's embedded preview) ; asking for it starts the RAW's full decode in the background (decode-ahead) unless `&warm=0` |
| `GET /m/api/ping` | `204`, no body. The iPhone app's connection check: it touches no database or file, so an answer means only that the PC can be reached. |
| `GET /m/api/warm?ids=<id>,<id>` | `204`, no body. Queues the named RAWs' full decodes in the background, most urgent first, at most 4, as a `view` picture request would. For cards the phone shows from its own saved copy (offline days), whose pictures never reach the server. Unknown ids, non-RAW files and junk are skipped. |
| `GET /m/api/info/<id>` | The camera details for the app's (i) sheet, read from the file with exiftool when first asked (~0.1 s) and kept in memory: `file`, `format`, `bytes`, `width`, `height`, `megapixels`, `camera` (e.g. "Sony ILCE-7RM3"), `make`, `model`, `lens`, `iso`, `shutter_s` (seconds), `aperture` (f-number), `focal_mm`, `focal_35mm`, `ev`, `program`, `metering`, `flash`, `white_balance`, `focus_mode` (exiftool's words), `taken` ("YYYY:MM:DD HH:MM:SS[.sub]", the camera's clock), `offset` ("-07:00"), `gps` ([lat, lon]), `place` (the nearest town, from the index). Anything the file lacks is `null`. `404` unknown id; `503 {error: "photo storage unavailable"}` when the NAS can't be reached; `415` when exiftool reads nothing. |
| `GET /m/api/face/<id>?s=small` | JPEG, 160 px square: a face (`large` is 480). See People. |
| `GET /m/api/export/<id>?s=large` | JPEG, longest side 3000, decoded from the original (about 1.5 s for a cold RAW) |
| `GET /m/api/crop/<id>?x=&y=&w=&h=` | JPEG crop at full resolution: centre `x`,`y` as fractions of the upright frame, `w`,`h` in source pixels (64–2400). Header `X-Crop-Box: left,top,w,h of WxH` gives the box actually cut and the full size. |
| `GET /m/api/export/<id>` | Full-size JPEG for saving: a RAW is decoded, with capture time and GPS in its EXIF; a JPEG or HEIC original is sent as it is. `?dl=1` makes it a download. |
| `GET /m/api/export/<id>?s=original` | The original file untouched (a RAW for editing), always a download, `Content-Disposition` carries the file name |

Add `look=auto` to apply the PC Auto look to rendered RAW exports, at full or large size.
The server decodes with the camera's white balance and extra highlight headroom, then applies
the look before resizing. Combine it with `gps=0` to keep the capture date and omit location.
Omit `look` for plain. Other values also give plain. The server ignores `look` for
`s=original` and for non-RAW files.

Add `gps=0` to any export to remove location metadata and keep the capture date. A rendered JPEG
omits the GPS IFD. A JPEG, HEIC or HEIF served in its original format is stripped in a temporary
copy using ExifTool. The copy keeps capture dates, orientation and color metadata. The source file
stays untouched. `s=original&gps=0` returns `415 {error}` for formats that cannot be stripped safely,
including RAW. If stripping or verification fails, the route returns `415 {error}`.
A successful `gps=0` response carries `X-Culling-Bay-Location: removed` and `Cache-Control: no-store`.
Omitting `gps` or using `gps=1` keeps the usual export metadata.

Unknown ids give `404 {error}`. Unavailable source storage gives `503 {error: "photo storage unavailable"}` so clients can retry. A readable file that cannot be decoded gives `415 {error}`.

## Import status

`GET /m/api/ingest-status` returns the watcher's current step and most recent finished import.
It reads `ingest-status.json` beside the photo database. All timestamps are ISO 8601 in UTC.

| Field | Type | Meaning |
|---|---|---|
| `state` | string | `running`, `waiting_copy`, `idle`, or `stalled` |
| `folder` | string? | Shoot folder name, such as `2026-11-30`. Null when idle. |
| `step` | string? | Current step, such as `faces`. Null when idle or waiting for a copy. |
| `step_number`, `step_total` | int? | Current step (1-based) and number of steps in a full import. Retry visits may finish after tagging. |
| `done`, `total` | int? | Photos attempted and queued for the current step when it reports counts. Null until counts are available. |
| `started_at` | string? | When the current folder's import started. |
| `updated_at` | string? | When the watcher last wrote status. |
| `last` | object? | `{folder, finished_at, photo_count}` for the most recent folder the watcher marked finished. The count is the number of photo files in that import's folder. |

The watcher shows one folder at a time and gives an active import priority over folders still
being copied. It keeps the running state between folders in the same pass. A running step refreshes
the timestamp about every 10 seconds. The route returns
`stalled` if a running update is over 20 minutes old and keeps the folder, step and last import in
the response. A missing or unreadable status file gives `200` with `state: "idle"` and null fields.
`last` first becomes available when the watcher finishes a folder after this feature is installed.

## What's waiting (for Photo Workflow, not the app)

`GET /m/api/waiting` lists what has not reached Lightroom yet. Read only; it never asks the Mac.

| Field | Meaning |
|---|---|
| `unsent` | `[{day, n, at}]`: decisions nobody has pressed Send for (`at`: the latest one) |
| `sent` | `[{day, n, at, overdue}]`: sent, with no answer from Lightroom yet. `overdue` counts those older than 3 hours, which Send offers again |
| `merges_waiting` | `[{id, kind, file, day, at}]`: finished merges still in the inbox |
| `merges_failed` | the same plus `reason`, in words: merges that failed on the PC. A later success clears it |
| `unmatched` | `[{day, file, at}]`: sent decisions whose photo Lightroom doesn't have |
| `held` | string?: why the Picked mirror held removals back, as of `index.generated_at` |
| `index` | `{state: fresh/stale/unknown, generated_at, age_s}` of the plug-in's `lr-index.tsv` |
| `plugin` | string?: the AI Cull Sync version that belongs with this server |

## Pipeline health (for the Pi status page, not the app)

`GET /m/api/pipeline-health` returns `{status: ok|warn|bad, alerts: [{level, title, detail, fix}], index, model,
last_ingest, recent, checked_at}`. Every alert is worked out from the pipeline's current state, so it clears
itself once fixed. An inactive ingest timer generates a bad alert. The failed-photo alerts and the `index` fields that go with them:

| Alert | When | `index` field |
|---|---|---|
| `N photos waiting for a retry` (warn) | rows with `status='error'` that another try can help: `size > 0`, `error_class != 'empty'`, `attempts < 4`. The watcher retries them every 15 minutes. | `retrying` |
| `N originals can't be read` (warn) | error rows that no retry will help: `size = 0`, `error_class = 'empty'` or `attempts >= 4`, minus the paths in `trial_out/known-unreadable.txt` (one path per line, `#` starts a comment, a missing file is an empty list) | `unreadable` (after that list), `acknowledged_unreadable` (the ones it removed), `unreadable_files` (up to 100 of `{path, size, error}`, sorted by path) |

`index.caption_errors` is every error row, retry or not, and is unchanged: the Pi dashboard may read it.

`Faces not grouped into people yet` (warn) appears when faces have been found at the current face version but
`face_groups_meta` has no `computed_at` (the `faces-group` step has never run); `People grouping is out of date`
(warn) when the last grouping is over a day older than the newest face. Both say to run
`photo_cull.py faces-group --db trial_out/trial.db`. A `faces-group FAILED` line in the log counts as resolved
once neither alert is showing.

`Ingest watcher hasn't run for N hours` (bad) appears when the ingest log exists and nothing has been written
to it for over 2 hours. The watcher writes a `poll: ...` line at least once an hour, even when nothing
changed. The log file's own modification time counts as activity too, because one long run can go hours
without a timestamped line while it writes the log all the time. `last_poll` is the time of the newest
timestamped line in the log (ISO, or `null` when there is no log). `poll:` lines are never read as failures.

## Panorama inspection and re-stitching

When a staged or imported panorama matches its original stack, `merged.pano`
describes the render. Use `revision` (also `pano_key` on the merged frame)
as the `pano` query parameter on preview and detail requests to refresh cached
images after a rebuild. All coordinates refer to the uncropped DNG. The
optional `crop` is a preview-only rectangle [x, y, width, height] in fractions
of that image. Older previews may use an estimated crop. Each entry in
`seams` is a line of normalized [x, y] points. An empty array means that
seam guidance is unavailable. `weak` and `included` contain original frame IDs.

When `retry` is true, send `POST /m/api/pano/<merged-id>` with
`{revision, included, full}`. Select at least three distinct source IDs.
The worker keeps capture order and uses full-size RAW decoding when `full`
is true. A request returns 202 when queued, 409 for stale, invalid or busy
renders, and 503 when the Lightroom inbox is unavailable.

Poll `GET /m/api/pano/<merged-id>` for `state` (idle, queued, running, done
or failed). Reload the day on completion. Only a successful render replaces
the staged DNG. Re-stitching changes neither source membership nor cull
decisions. The ingest worker and review server share `trial_out/mobile/pano-jobs`.

## Comparing an HDR merge with a RAW

For the RAW or merge card. Both sides are developed the same way: the merge's colours, equal brightness, no tone
curve, full range. The app tones both alike. Works for our merges and Lightroom's.

* `GET /m/api/compare/<merge-id>/<raw-id>` returns `{key, width, height, clipped_pct, spots, scale}`. The first
  request for a pair takes about 10 s (it is then kept on disk); `?warm=1` starts that in the background and
  answers 202. 404 unless the two are an HDR and a RAW of the same folder; 415 or 503 when it can't be made.
  `spots` are places worth a close look, `[x, y]` as fractions or null: `highlights` (detail the merge has where the
  RAW is clipped), `shadows` (the darkest area with detail) and `face` (the largest one of a person). `clipped_pct` is how much
  of the RAW is clipped.
* `GET /m/api/compare/<key>/<side>/fit.jxl`, side `raw` or `merge`: 1616 px, 16-bit JPEG XL. The RAW is moved to
  lie exactly on the merge.
* `GET /m/api/compare/<key>/<side>/map.jxl`: one channel, the same size. How bright each area is.
* `GET /m/api/compare/<key>/<side>/crop.jxl?x=&y=&w=&h=`: full resolution, 64 to 1600 px a side, `X-Crop-Box` as for
  `crop`. The same request gives the same spot on both sides.

The numbers are not colours to show. With `v` = code / 65535, light is `(2^(v * range) - 1) / slope - floor`, linear
sRGB with white at 1 and highlights above it. The map is `map_low + v * (map_high - map_low)` stops from middle grey
(0.18). Pictures never change under a key.

## HDR inspection

An HDR stack with a matched pair has `merged.hdr_value.inspection`. Use its
`key` (also `hdr_key` on the merged frame) on **both** sides of a comparison.
The IDs are the merged frame and `merged.hdr_value.base_id`. A revision is
valid only for the indexed pair. Missing or stale pairs should show an
unavailable state. Older merges have no inspection data.

* `GET /m/api/img/<id>?hdr=<key>&ev=0` returns a fit preview.
* `GET /m/api/crop/<id>?hdr=<key>&ev=0&x=0.5&y=0.5&w=900&h=900` returns a source-resolution crop. Request the same coordinates and shift for both images. Available shifts are −2, 0 and +2.5 EV.
* `GET /m/api/hdr-map/<merged-id>?hdr=<key>&mode=map` returns a transparent PNG. Orange shows the darker exposures’ contribution, cyan the brighter exposures’ contribution in shadows and purple the contribution suppressed by motion protection. With `mode=clipped`, red marks base saturation, blue marks deep shadows and pink marks saturation with no usable replacement.

The four optional normalized targets are `highlights`, `shadows`, `motion` and
`remaining`. Each is an [x, y] pair or null. Percentages cover the whole image.
Recovered area counts saturated base pixels with donor support. Shadow stops
estimate the benefit from collected light under a shot-noise model. Neither
measure verifies that detail is sharp. The separate `warning` can accompany
a useful merge.

The merge worker and review server must share `CULL_HDR_ASSETS` (default
`trial_out/hdr-assets`). Each revision contains six full-resolution JPEGs,
fit previews and two overlays. Keep referenced revisions alongside the index.
Budget disk space and plan retention before reprocessing a library.
