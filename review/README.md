# Run monitor + Culling Bay Mobile (local web app)

`review/server.py` serves two things on port 8000:

- **`/`** — the run monitor for `photo_cull` ingest: progress, throughput, errors and GPU, with
  controls to steer the runs. Nothing is ever written to the NAS.
- **`/m`** — Culling Bay on a computer: culling, search, the gallery and Practice (below). On the
  iPhone, Culling Bay is the native app (`ios/`); its builds are served at `/m/ios/`.

The desktop page's Review, Search, Bursts, Feedback and Tune tabs were retired on 2026-10-17:
the AI verdicts, stars and burst picks weren't used for culling, and `/m` covers culling and search.
`/api/semantic_search` stays, because the Lightroom plugin's semantic search command calls it.

## Run

```bash
./venv/bin/python review/server.py \
    --db trial_out/trial.db \
    --log trial_out/run.log \
    --folders /mnt/passport/Pictures/2024 /mnt/passport/Pictures/2025
```

Open **http://127.0.0.1:8000**. The installed service also listens on the PC's Tailscale
address for the Mac, iPhone, and Pi. It retries startup if Tailscale has yet to assign the
address. Repeat `--host` for each address to listen on. Add `--trusted-host` for any additional
name clients use to reach the server.

- Reads the cull DB **read-only** (WAL-safe while a run is in progress).
- The phone app's decisions go to a **separate** annotations DB (default `annotations.db` beside the `--db` file),
  so there is zero write-contention with the running culler.
- Thumbnails are generated from the embedded RAW previews and cached in `review/cache/`.
- `--folders` enables **Resume / Redrive** on the monitor.

## Memory

A full decode briefly needs 0.5 to 1 GB, far more than the picture it produces, and a merged DNG has no
embedded preview, so even its thumbnail needs one. `review/decode_memory.py` keeps the decodes in progress,
the frames kept for the next 1:1 check and the Auto renders within one budget: a decode drops the least
recently used frames to make room, then waits for another decode to finish.

- `CULLING_DECODE_MB` defaults to 2300, which suits a 4 GB container: the server itself uses about 1.1 GB.
  Raise it with the container limit. At 2300, zooming about a dozen of the largest merges at once is about
  half as fast as with 4300 in a 6 GB container; ordinary paging is not affected.

## Mobile Auto export

The image server can use optional PyTorch for RAW Auto JPEGs. It uses GPU RAW decode for supported
Bayer files and LibRaw decode for other RAWs. CUDA admission checks free VRAM after acquiring a
process-wide lock with a three-second timeout. A declined or failed GPU attempt uses the existing
CPU renderer. The first export initializes CUDA on demand. DAN-362 can replace the admission logic in
`review/gpu_export.py` at `GpuGate.acquire` with a scheduler lease.

- `CULLING_GPU_EXPORT=auto` (default) uses CUDA when available. Set `off` to force the existing
  CPU renderer or `cpu` to exercise the Torch renderer on a CPU. See `requirements-gpu.txt` for
  the optional CUDA build.
- `CULLING_GPU_MIN_FREE_MB` defaults to 2048 MiB of free CUDA memory.

When the Share or Save sheet opens with Auto enabled, the iPhone posts RAW IDs to
`/m/api/export/prepare` with a body such as `{"ids":[12,13],"s":"large","look":"auto"}`. Share
uses `large` (longest edge up to 3000 px) and Save as JPEG uses `full`. The server accepts up to
20 IDs and responds with HTTP 202 and `{"queued":n}`. One worker renders in order. A newer
hint replaces pending work, and the active render finishes. A request without `look=auto` warms
the regular RAW decode instead.

The JPEG request reuses a ready render or waits for one in progress. The image cache has a
120-second TTL and a 600 MiB limit with oldest-first eviction. EXIF and GPS options are applied
when each JPEG is encoded.

## Monitor

Live progress / throughput / ETA / errors / GPU, by year and by folder, the last photo processed,
and what's up next. **Pause** (SIGINT to every running `photo_cull.py run`), **Resume**,
**Redrive** failures, **Export** a CSV+XMP snapshot, and switch the bulk-run timer on or off.
The topbar widget refreshes every 5 s, the page every 8 s.

## Culling Bay on a computer (`/m`)

Cull a day from the NAS, then send the flags to Lightroom. Open `http://100.82.57.4:8000/m/`
over Tailscale on the Mac or the PC, beside Lightroom. The web app is desktop only (since
2026-11-24): a phone or tablet (no hover and a coarse pointer, or a phone or tablet in the user
agent) gets a short page pointing to the iPhone app and `/m/ios/`, where its builds are. In a desktop
window narrower than 900 px, the culling controls move below the filmstrip. There is no service worker or
web app manifest any more (`desktop.js` removes one an older version registered).

- **Shared by Cull, Gallery and Practice** (`shared.js`): the details drawer (I, or the button in the
  rail) with Find in Lightroom, the camera details and the people in the photo; and a line under the
  header while an import runs, waits or has gone quiet. Days also says when the last import finished.
- **People** (`people.js`, in the Gallery): name groups of faces, answer "Is this ...?" and "Maybe not
  ...?" a batch at a time, rename, merge, manage faces, and "Not ..." on someone's photos.
- **Saving from the Gallery** offers the PC's Auto look for JPEGs made from RAWs (remembered) and
  Remove location (off each time; the download is refused unless the server says it was removed).
- **Likely rejects** is optional on scored days. Open it from the cards or day grid. Scenes stay in
  shot order. Click a photo to mark or spare it, or open a burst to inspect its frames. Faded
  neighbours are for context. **Reject N** rejects every frame in the marked stacks of that row
  in one undoable action (up to 500 frames). In Cards, use the arrows to move between marked
  stacks, X to reject, P to keep or choose burst frames, and **Not sure** to leave a stack for
  the normal pass. Marks and skips are local to the open day. Only decisions go to the server.
- **Best scenes first** orders scenes by their best-ranked stack and keeps shot order inside each
  scene. Suggested stars and side-by-side comparisons are hints. Search results retain their
  matches-first order.
- **Normal pass** uses one stack per card, the photo beside a rail with its details, the RAW at
  1:1 where the camera focused (Sony, Canon and Nikon AF points) and the buttons, and the day's
  filmstrip below. Lightroom's keys: P keep, X reject, 1-5 keep with stars, arrows to browse, Z
  (or a click on the photo) for the 1:1 focus check, Ctrl/Cmd+Z undo (Backspace too, on a card
  or in a burst), ? for the full list. Keys with Ctrl, Cmd or Alt are the browser's, and a mouse
  drag never decides. Esc goes back from the picker, focus, grid or review but never leaves a
  card: Days is the way out, and each day keeps its Undo until the page is closed. The AF button
  shows a box on the photo where the camera focused.
- **Stars:** a row of five under a single photo keeps it with that rating in one tap (5 is Hero).
- **Stacks** follow the camera where it says: on the Sony, one shutter press is one stack, and
  brackets are exact (`photo_cull.py shotinfo` reads the tags). Other cameras use a 2-second gap.
- **Bursts** open in the burst picker, as on the iPhone: a filmstrip whatever the burst's size,
  opening on the sharpest frame (P or Choose) with nothing ticked, or on the frame you were
  looking at (Enter, a number key, or Keep on the 1:1 focus check, whose Reject reads "Reject all
  N"). The rail's 1:1 shows every frame at the lead frame's AF point, and a star row rates the
  frame you're on and ticks it. "Keep 2 · reject 3" keeps what is ticked and rejects the rest with
  the note `Burst reject · kept DSC05039, DSC05040`; with nothing ticked, Enter does nothing.
- **Going back** through a day, each decided stack shows it on the photo: a green, gold or red
  outline, rejects greyed, a line such as "Kept DSC04776 · 1 other rejected ★★★", and the button
  that made the decision pressed.
- **Budget:** 10 kept stacks per hour of shooting (pauses over 10 minutes don't count; at least
  5), counted per stack, so a whole panorama or bracket is one. A "Kept 7 of 10" bar turns amber
  over budget, and if you finish over, the review lists your kept stacks to trim. Stacks you kept
  in Lightroom count toward it and are skipped.
- **Review:** click a reject to see it large, step through the day's rejects with the arrows, and Rescue any.
  Opening the review reloads the day, so what Lightroom's last sync said (landed, your own flag
  kept, not found) is current, as on the iPhone.
- **Day grid:** the grid button on the cards or the review toggles to every photo of the day:
  picks outlined (Hero in gold), rejects greyed, your Lightroom stars shown, filters for All /
  Picks / Rejects / Unflagged. Each photo shows Culling Bay's decision, or your Lightroom flag where
  it has none (or yours won). Click a photo to open its card.
- **Start over:** "Start this day over", at the foot of the day grid and the review, clears the
  day's Culling Bay decisions and starts it again from the first stack. It works until anything from
  the day has reached Lightroom; rows already queued in the inbox are taken back out.
- **Unsent:** each day row shows how many decisions haven't gone to Lightroom ("46 unsent"; a
  finished day with some reads "Finished, not sent"). **Send to Lightroom** at the top of the
  Days list (shown when any day has some) sends many days at once, as the iPhone's Send all
  does: finished days are ticked, the others listed unticked.
- **Send:** queues the day into `AICullInbox/cull-decisions.tsv`. The AI Cull plugin applies it
  on the next **Sync AI Cull Data**, or (v2.1) offers it when Lightroom starts, and leaves a
  receipt, which the app reads back: landed, your own flag kept, or not found.

The AI's keep/review/reject verdicts are never shown. What the app shows is measured: each
burst leads with its sharpest frame, exposure brackets and likely panoramas suggest Keep all,
and badges mark Blown, Dark and Softer (than the burst's sharpest) frames. Rules in
[`stacks.py`](stacks.py); routes in [`mobile.py`](mobile.py); the app in [`static/m`](static/m).
Decisions live in `cull_*` tables in `annotations.db`, keyed by file path.

Tests (from the repo root):

```bash
./venv/bin/python -m unittest discover -s review/tests -t .   # rules, API, phone->Lightroom->phone
./venv/bin/python -m unittest discover -s review/tests/web     # the web app in headless Chromium
```

Both use the real `trial.db` read-only and a throwaway `annotations.db` and inbox. The browser
suite ([`tests/web`](tests/web/README.md), Playwright from `requirements-dev.txt`) runs its own
server on port 8813, stubs the pictures, and skips when Playwright or its Chromium is missing.
It replaced `ui_smoke.py` (headless Firefox over WebDriver) on 2026-11-24.

**Days** keep their scroll position and open years when you come back from a day; the list is
fetched again with the server's ETag (a 304 when nothing changed) and redrawn only if it changed.
They are grouped by year and month, under an **On this day** lane (unculled days from this
week in earlier years); a shoot under 48 hours old is marked Resting. **Search** finds days by
words, places, dates ("snow 2019") or meaning, ranking three signals together
([`search.py`](search.py)): words in captions, tags and towns; caption meaning
(`nomic-embed-text`, `photo_cull.py embed`); and picture meaning from CLIP embeddings of the
photos themselves (`photo_cull.py embed-images`, ViT-B/32 on the CPU, model in `models/`). A
result opens its day with the matching stacks first, and **More like this** in a photo's
details lists other days with similar pictures. A **Place** view groups days by region. Places come from `photo_cull.py geotag`: GPS read
from EXIF with exiftool, then the nearest town with 1,000+ people from GeoNames, offline. The
data lives in `trial_out/geo` (download it as `geotag --help` says; GeoNames is CC BY 4.0). Only
some frames have GPS: the Sony when it is paired with a phone, and iPhone shots. The ingest
watcher geotags each new shoot.

**Day summaries:** each day shows two lines (what the day was, then its highlights), written
by a local text model (`qwen3.5:9b`) from the annotations `photo_cull.py` already made: one
caption line per burst in shot order, the GPS towns and the commonest subjects. Run
`photo_cull.py daysum`; the ingest watcher does it per new shoot, and a day is summarised again
only when its facts change. Search matches the summaries too.

**People** (server half; the app screens come later): `photo_cull.py faces` finds every face in each photo's
preview, `photo_cull.py faces-group` clusters them by who they look like across the whole library (the
ingest watcher runs both per shoot), and Danny's names and corrections go to `people`, `face_yes`, `face_no` and
`face_ignored` in `annotations.db`. [`people.py`](people.py) works out from those who is in which photo (auto-filing,
"Is this ...?" suggestions, unnamed groups worth naming), and the gallery search finds photos by name. The
design and the measurements behind its thresholds are in [`PEOPLE.md`](PEOPLE.md); the routes in [`API.md`](API.md).
`PeopleFeed` there also writes `people.tsv` to the Lightroom inbox 10 s after who is in which photo changes, and the AI
Cull plugin (2.3.0) turns it into `People > name` keywords (see "Lightroom: `people.tsv`" in [`API.md`](API.md)).

**Lightroom read-back:** each sync, the plugin reports every selected photo's flag and rating.
A stack you picked, or rated, in Lightroom counts as done in Culling Bay (a reject flag still
rejects), and a Culling Bay decision that loses to your own flag shows under "Your Lightroom flag won".

## Timing (`trial_out/perf.jsonl`)

Every request is timed by `review/perf.py` and written as one JSON line to `trial_out/perf.jsonl`
(change it with `--perf-log`; rotated at 20 MB, three old files kept).

- **Each line:** the route, status, handler time (`ms`), time until the body was sent (`send_ms`), size and caller.
- **Stages:** the parts a handler times, e.g. `load`, `full_decode`, `decode_wait`, `encode`, `receipts`, `days_rebuild`, `caption_query`, `picture_query`.
- **Facts:** e.g. `cache=hit|miss`, `decode_cache`, `days_cache`, `served=original`.

Responses also carry a `Server-Timing` header with the same stages, so a browser's developer tools show them.

The phone pages load `static/m/perf-client.js` and send their own measurements to `POST /m/api/perf`:

- **Every `/m/api` fetch,** as the phone saw it: waiting in the browser's queue, first byte, download, and browser-cache hits.
- **Moments you feel:**
  - `card_photo`: a cull card's photo ready after it is drawn, marked `waited` or `prefetched`;
  - `day_open`;
  - `viewer_first` (the thumbnail up, at once), `viewer_photo` (the sharp 1616 px picture) and `viewer_hd`;
  - `results_ready`;
  - `save_ready`.

These are logged as `kind: "client"`. Summarise both with:

    ./venv/bin/python review/perf_report.py              # last 24 h; --hours 168 for a week, --route img to filter

The access log in the journal (`journalctl --user -u photo-review`) is unchanged.

## Notes

- Single-theme dark by design (a darkroom tool).
- "100% zoom" is at the embedded-preview resolution (~1.6 MP for Sony ARW); true
  pixel-peeping would require demosaicing the RAW.
- Everything is localhost and read-only against your library.
