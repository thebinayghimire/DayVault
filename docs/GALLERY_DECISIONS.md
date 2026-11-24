# Gallery — Implementation Decisions, Assumptions & Self-Audit

This document records the engineering choices made while adding the DayVault
Gallery. It is deliberately conservative: whenever the brief left a choice open,
the implementation picked the option that preserves the existing invariants.

## Assumptions

1. **Ledger table names.** The existing ledger is `uploads` (not `assets`). All
   gallery tables reference `uploads(id)`; the public API still calls items
   "assets" because that is the user-facing concept.
2. **Legacy rows.** Uploads that predate metadata extraction remain visible. The
   gallery left-joins `asset_meta` and falls back to `capture_date` /
   `upload_timestamp` and `media_type`. Timeline counts are therefore never
   empty after a migration, even before a backfill.
3. **Timezone.** `taken_at_utc` is authoritative and `tz_offset_min` is the
   offset in effect at capture. Grouping and display use a fixed offset derived
   from those two values. This is correct for capture-time local dates and
   avoids relying on the current system timezone. If no timezone is known,
   EXIF `OffsetTimeOriginal` is used, then the Mac's local offset for that
   instant, then UTC.
4. **Place data.** Only Apple's `osxphotos` reverse-geocoded place is ever
   stored. EXIF/pyicloud GPS is stored as coordinates only; no online geocoder
   is called. pyicloud location is treated as unavailable, as instructed.
5. **FTS5.** FTS5 is used when the SQLite build provides it (the normal macOS
   case). If `CREATE VIRTUAL TABLE ... fts5` fails, the tracker records that
   fact and the gallery uses parameterised, escaped `LIKE` queries with
   supporting indexes instead. Search results are equivalent; only ranking
   differs.
6. **Thumbnail format.** Pillow WebP is used when available, otherwise JPEG.
   Both are generated at a longest side of 300 px, quality 70, orientation
   applied. Videos use an AVFoundation frame.
7. **Placeholder format.** `asset_meta.placeholder` stores 36 bytes: a 4×3
   average-colour grid (12 RGB triples). The API expands this to hex colours so
   the browser can paint a blurred mosaic without extra network requests.
8. **Preview conversion.** Browser-displayable originals (JPEG, PNG, WebP, MP4)
   are streamed directly. HEIC/HEIF/RAW/TIFF are fetched on demand into the LRU
   cache, converted to a maximum 2048 px JPEG using macOS `sips` (falling back to
   ImageIO), and served from the cache. Video "preview" returns the stored
   thumbnail; full video uses `/original`.
9. **On-demand originals.** When an original is only on Telegram, the gallery
   fetches it lazily through `MediaFetcher` into the LRU cache's `media/`
   subdirectory (mode `0600`) and serves it from there with Range support, so
   repeated views (and video scrubbing) do not re-download. The same fetch feeds
   preview generation. The fetch is bounded (3 concurrent), single-flight per
   asset, and honours Telegram flood waits by surfacing a user-visible `flood`
   state with `retry_after`. Files land under `<preview-cache-root>/media/`, so
   the LRU cap, `dayvault status`, and `dayvault cache-clear` cover them too.
10. **Cache locations & opt-in.** `~/.dayvault/thumbs.db` and
    `~/.dayvault/cache/` are the only new persistent media stores. They are
    disposable, rebuildable, bounded, mode `0600`/`0700`, and empty until the
    user runs a backfill or opens a preview.
11. **Demo isolation.** `gallery-demo` and `web --demo` use
    `~/.dayvault/demo/` exclusively (`dayvault-demo.db`, `thumbs-demo.db`,
    `media/`, `settings.json`, `cache/`, `staging/`). No default `UploadTracker`,
    Keychain, Telegram session, or real ledger path is touched. The demo preview
    cache is rooted inside the demo directory, never `~/.dayvault/cache`.
12. **Demo is read-only.** In demo mode `/preview` and `/original` serve
    synthetic files from the demo media directory, and every state-changing
    gallery route (fetch, restore, backfill) returns `403` — there is no
    Telegram message to fetch or restore from.
13. **Backfill coordination.** Backfill never downloads from Telegram: it only
    re-runs the local metadata extraction pipeline and regenerates thumbnails
    for ledger rows whose source file is present locally. `--redownload` only
    adds rows whose `meta_version` is stale. A web-triggered backfill refuses to
    run while a sync is active (`is_busy` guard) and the runner also stops for
    low battery (non-AC, <20%), offline network, or user cancellation between
    assets. The CLI and web share the same `BackfillRunner`; a second concurrent
    invocation raises `BackfillBusyError`.
14. **Backfill progress.** The CLI prints progress. The same engine is exposed
    through the web API (`GET/POST /api/gallery/backfill`), where progress is
    sent over the existing SSE bus as `backfill_started` / `backfill_progress` /
    `backfill_completed` / `backfill_cancelled`. This is an additive endpoint
    beyond the required read API.
15. **Bulk restore.** Restore requests are queued through one `RestoreService`
    batch task, preserving the existing single-flight, atomic-link and SHA-256
    behaviour. There is no parallel restore. Bulk restore is disabled in demo
    mode both in the UI and via `403`.
16. **Media upload guard.** Gallery code never uploads media. The only new media
    work (metadata + thumbnail) runs inside the existing staging window and is
    wrapped so any failure is ignored by the uploader. `MediaUploadBlockedError`
    is untouched.
17. **Log redaction.** `GalleryLogFilter` scrubs GPS coordinates, addresses, and
    place names from INFO+ records (bare decimal coordinate pairs and
    location-keyed values). Redaction is deliberately conservative — a pair such
    as "1.4, 3.2" is redacted too, because it is syntactically
    indistinguishable from a coordinate pair. Plain filenames and integer pairs
    are preserved.

## Milestones

| Milestone | Contents | Tests / commit |
|---|---|---|
| M1 | Schema/migrations, `metadata.py`, thumbs.db, ingest hooks | `gallery: M1 ...` |
| M2 | Demo database/images, `gallery-demo`, `web --demo` | `gallery: M2 ...` |
| M3 | Timeline/heatmap/assets/detail/thumb/places/suggest APIs | `gallery: M3 ...` |
| M4 | Grid, scrubber, heatmap, search, lightbox, info panel | `gallery: M4 ...` |
| M5 | On-demand Telegram streaming, LRU `media/` cache, Range, fetch UI | `gallery: M5 ...` |
| M6 | Backfill, log redaction, status, cache-clear, docs | `gallery: M6 ...` |

## Self-audit (final)

Each core invariant and milestone requirement is checked against the final
code and the hermetic suite. Commits: M1 `dd1fa06`, M2 `c769a34`,
M3 `52fc39b`, M4 `98f916e`, M5 `20d9c6c`, M6 `ebece48` (plus docs commit).

### Browsing is SQLite-first; Telegram is opt-in
- The timeline, heatmap, assets, detail, thumb, places, suggest, and stats
  endpoints read only SQLite (`GalleryRepository` + `asset_meta`/`asset_tags`/
  FTS5) and the thumbs DB. `MediaFetcher` is the only gallery path that touches
  Telegram, and it is invoked solely by `/preview`, `/original`, `/motion`, and
  the explicit `POST .../fetch` — never by list/detail pages.
- Verified by `tests/test_gallery_api.py` (API shapes, keyset pagination, CSP),
  `tests/test_gallery_fetch.py` (fetch + Range integration), and the demo
  browser session (all views load with zero network beyond the loopback server).

### Persistent stores are only thumbs.db + LRU cache, both rebuildable
- `~/.dayvault/thumbs.db` and `~/.dayvault/cache/` (previews + `media/`) are the
  only new persistent media stores. Both are reported by `dayvault status`
  (thumb count/size, cache size/cap/path, indexed assets, FTS5 availability,
  backfill pending) and wiped by `dayvault cache-clear`. `PreviewCache.purge`
  runs after every write and on startup to enforce the cap; `media/` files are
  included recursively. Covered by `tests/test_gallery_api.py`,
  `tests/test_gallery_backfill.py`, and `tests/test_gallery_demo.py`.

### Web exposure stays loopback-only and read-only except RestoreService
- The server still binds `127.0.0.1`, validates Host/Origin/Sec-Fetch-Site, and
  serves the strict CSP (`img-src 'self' data: blob:`, `media-src 'self'
  blob:`). Gallery mutation is limited to `POST .../restore` (existing
  `RestoreService`), `POST .../fetch` (on-demand Telegram download), and
  `POST /api/gallery/backfill` — all behind the Origin/Sec-Fetch-Site check and
  all returning `403` in demo mode.

### Zero frontend toolchain / external assets
- All gallery UI is vanilla HTML/CSS/ES6+ served from `dayvault/static/`
  (`gallery.css`, `gallery.js`, `gallery-lightbox.js`, `gallery-timeline.js`).
  No npm, build step, CDN, web fonts, map tiles, or telemetry. The only outbound
  network is Telegram (fetcher) and iCloud (existing sync). `node --check`
  passes on all three gallery JS files; the browser session showed no console
  errors.

### Upload semantics untouched
- `MediaUploadBlockedError` and the `allow_media_upload=False` guard are
  unchanged. Ingest-side gallery hooks run inside the existing staging window,
  wrapped so extraction/thumbnail failures never block an upload, and the
  staging purge still runs in `finally`. Covered by the M1 ingest tests and the
  `tests/test_gallery_metadata.py` suite.

### Permissions and log privacy
- All new files are created mode `0600`, directories `0700`, with the process
  `umask 0077` (session manager). `GalleryLogFilter` scrubs GPS coordinates,
  addresses, and place names from INFO+ output and is installed by
  `dayvault web` (live and demo). `redact_location` + `GalleryLogFilter` are
  covered by `tests/test_gallery_backfill.py`.

### Metadata extraction
- Source priority osxphotos → EXIF/ImageIO → pyicloud → AVFoundation; `+05:45`
  style offsets supported; `taken_at_utc` authoritative with `tz_offset_min`;
  local capture date grouping; GPS-only leaves `address` NULL; Live Photo
  metadata is stored on the still. See `tests/test_gallery_metadata.py`.

### Schema, search, pagination
- `asset_meta` / `asset_tags` / FTS5 (with parameterised `LIKE` fallback when
  FTS5 is unavailable) are created and indexed in the tracker. Keyset
  pagination on `(taken_at_utc, asset_id)` — never OFFSET — is used by
  `/api/gallery/assets` (asserted in `tests/test_gallery_api.py`).

### Backfill
- `dayvault backfill-metadata [--limit N] [--redownload]` is resumable and
  idempotent (candidates re-derived each run from `uploads LEFT JOIN
  asset_meta`), honours busy-check / power / network / cancellation guards,
  tracks `meta_version`, and publishes SSE progress. Covered by
  `tests/test_gallery_backfill.py` (17 tests) and exercised end-to-end against
  the demo data set.

### Required APIs
- Timeline, heatmap, assets, detail, thumb (ETag/long cache), preview (2048
  JPEG; HEIC via `sips`/ImageIO into LRU), original (Range), motion (Range),
  places, suggest, restore — all present under `/api/gallery/*` and covered by
  `tests/test_gallery_api.py` + `tests/test_gallery_fetch.py`.

### Telegram bridge
- Scheduled with `asyncio.run_coroutine_threadsafe` onto the app loop, never
  taking the coordinator lock (no deadlock with the sync loop). The fetcher
  pulls single Telegram messages by id with a 3-download semaphore, single
  flight per asset, FloodWait retry-after surfaced as a user-visible `flood`
  state, and Live Photo companions fetched together. Telegram pagination is not
  needed because browsing paginates on the SQLite side (keyset); `iter_download`
  offset/limit intent is satisfied by that keyset pagination plus per-asset
  single-message fetches.

### Frontend
- Day sections with sticky headers, IntersectionObserver lazy loading +
  `content-visibility: auto`, year/month scrubber, sidebar filters + heatmap,
  debounced search with suggestions/chips, lightbox with keyboard/swipe/zoom,
  info panel, places view, multi-select bulk restore, dark-first/light themes,
  reduced-motion support, and accessibility labels. Verified in the demo browser
  session (40/40 cells, filters, lightbox, places, select, empty states, demo
  read-only guards).

### Test coverage
- Gallery-specific tests: `tests/test_gallery_metadata.py` (29), `test_gallery_demo.py`
  (8), `test_gallery_api.py` (15), `test_gallery_fetch.py` (10), `test_gallery_backfill.py`
  (17) — 79 gallery tests on top of the pre-existing suite (303 total, all
  passing). All are hermetic: real small JPEGs are synthesized with Pillow and
  Telegram/Keychain/network are mocked.

