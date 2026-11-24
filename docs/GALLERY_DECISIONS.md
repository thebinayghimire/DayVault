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
9. **Original downloads.** Originals are streamed straight from Telegram with
   Range support and are not persisted. Previews deliberately use the LRU cache
   so repeated HEIC views do not re-download. The cache is always purged to its
   configured cap after each write and on startup.
10. **Cache locations & opt-in.** `~/.dayvault/thumbs.db` and
    `~/.dayvault/cache/` are the only new persistent media stores. They are
    disposable, rebuildable, bounded, mode `0600`/`0700`, and empty until the
    user runs a backfill or opens a preview.
11. **Demo isolation.** `gallery-demo` and `web --demo` use
    `~/.dayvault/demo/` exclusively (`dayvault-demo.db`, `thumbs-demo.db`,
    `media/`, `settings.json`, `cache/`, `staging/`). No default `UploadTracker`,
    Keychain, Telegram session, or real ledger path is touched.
12. **Demo previews.** In demo mode `/preview` and `/original` serve synthetic
    files from the demo media directory. Restore is intentionally unavailable in
    demo mode (there is no Telegram message to restore).
13. **Backfill lock.** `--redownload` requires the web lock *not* to be held and
    takes a dedicated `backfill.lock`. This avoids two Telethon downloaders
    competing for the same session. Without `--redownload`, only the local
    read-only Photos library is used.
14. **Backfill progress.** The CLI prints progress. The same engine is exposed
    through the web API (`POST /api/gallery/backfill`), where progress is sent
    over the existing SSE bus as `gallery_backfill_progress`. This is an additive
    endpoint beyond the required read API.
15. **Bulk restore.** Restore requests are queued through one `RestoreService`
    batch task, preserving the existing single-flight, atomic-link and SHA-256
    behaviour. There is no parallel restore.
16. **Media upload guard.** Gallery code never uploads media. The only new media
    work (metadata + thumbnail) runs inside the existing staging window and is
    wrapped so any failure is ignored by the uploader. `MediaUploadBlockedError`
    is untouched.

## Milestones

| Milestone | Contents | Tests / commit |
|---|---|---|
| M1 | Schema/migrations, `metadata.py`, thumbs.db, ingest hooks | `gallery: M1 ...` |
| M2 | Demo database/images, `gallery-demo`, `web --demo` | `gallery: M2 ...` |
| M3 | Timeline/heatmap/assets/detail/thumb/places/suggest APIs | `gallery: M3 ...` |
| M4 | Grid, scrubber, heatmap, search, lightbox, info panel | `gallery: M4 ...` |
| M5 | Telegram Range streaming, LRU cache, `cache-clear`, restore | `gallery: M5 ...` |
| M6 | Backfill, log redaction, status, docs | `gallery: M6 ...` |

## Self-audit (final — see end of M6)

To be completed after the last milestone. Each section-2 invariant is checked
against the final code and test suite.
