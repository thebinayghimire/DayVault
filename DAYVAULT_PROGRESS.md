# DayVault — Project Architecture & Progress

**Git Branch:** `main`  
**Version:** `0.4.0`  
**Test Suite:** `335/335` passing (`.venv/bin/pytest tests/ -q`)

---

## 1. Current Status Overview

| Phase / Component | Status | Notes |
|---|---|---|
| **Phase 1: macOS Keychain & Telethon Auth** | **Complete** | Credentials stored in macOS Keychain (`DayVault`), `0700`/`0600` session locked down, Saved Messages verified. |
| **Apple Photos Discovery & Bit-Exact Export** | **Complete** | Read-only SQLite + `osxphotos` inspection and SHA-256 verified exports working. |
| **Phase 2: Single Photo Upload (`document` mode)** | **Complete** | Full original-quality upload verified bit-for-bit against SHA-256 hash. |
| **Phase 2: Single Photo Upload (`preview` mode)** | **Complete** | `.HEIC` converted via `sips` & uploaded as inline photo preview. |
| **Phase 2: Multi-Photo Album Upload (`preview`)** | **Complete** | Grouped album upload (`SendMultiMediaRequest`) working for up to 10 photos. |
| **Phase 2: Real iPhone Video Streaming** | **Complete** | 4K video streamed from iCloud to Telegram with `supports_streaming=True`, exact size match, and **0 MB permanent Mac storage** (transient buffer purged). |
| **Direct iCloud-to-Telegram Pipeline (Zero Mac Storage)** | **Complete** | Implemented `dayvault.icloud` with `pyicloud`: streams 1 asset at a time from iCloud, uploads to Telegram, and immediately deletes transient file. **0 MB permanent Mac storage.** |
| **Phase 3: Sync Coordinator & Retries** | **Complete** | `dayvault.coordinator` owns one Telegram client, one iCloud manager, and exactly one sync session. Discovery, dedup, newest-first selection, retry with backoff + jitter, FloodWait handling, pause/resume/cancel, preflight auth, and battery/LPM/network/disk guards. |
| **Phase 3: Autonomous Scheduler** | **Complete** | `dayvault.scheduler` supports realtime (every 60s), hourly, 6h, 12h, daily 02:00/08:00, continuous, and disabled. Catch-up after sleep/restart, no overlap with manual runs, wake on settings change. |
| **Phase 3: Realtime iCloud Photos Watcher** | **Complete** | Incremental newest-first CloudKit scanning (`discover_new_media`), early-exit deduplication via SQLite ledger (`~/.dayvault/dayvault.db`), steady-state checks, zero permanent Mac storage, and live Telegram auto-sync. |
| **Phase 3: Local Web Dashboard** | **Complete** | `dayvault.web_server` serves a loopback-only, dependency-free dashboard with full REST API, SSE live updates, security headers, Host/Origin validation, and a 1 MB JSON body cap. |
| **Phase 3: launchd Autostart** | **Complete** | `dayvault.daemon` generates a least-privilege LaunchAgent (`com.dayvault.web`), writes it atomically with mode `0600`, and never includes secrets. Installed and loaded on explicit user command. |
| **Phase 4: Restore & Export** | **Complete** | `dayvault.restore` restores successful backups from Telegram with SHA-256 verification, conflict-safe names, atomic hard-link finalization, `0700`/`0600` permissions, one-at-a-time execution, a `restores` ledger, dashboard actions/history, and `restore` / `restore-list` CLI commands. |
| **Phase 5: Apple Deep Hooks — Real-Time WAL Replication & Live Photos** | **Complete** | Kernel-level macOS `kqueue` reactive WAL listener (`Photos.sqlite-wal`) with sliding window debounce. Full Apple Live Photo twin support (`makelive.make_live_photo`), dual-asset Telegram streaming, bit-exact and preview restore with Live Photo metadata re-binding, AVFoundation Media Engine acceleration, and Nothing OS x Apple dashboard LIVE telemetry. |
| **Phase 6: Date-Organized Gallery** | **Complete** | SQLite-first photo browser (`metadata.py`, `thumbs.py`, `gallery.py`, `preview.py`, `fetch.py`, `backfill.py`, `demo.py`) with timeline/heatmap/places/search/lightbox, on-demand Telegram streaming into an LRU cache, demo isolation, `backfill-metadata`, `cache-clear`, and gallery status reporting. M1–M6; see `docs/GALLERY_DECISIONS.md`. |
| **Phase 7: Multi-Source Sync (Google Photos + Guided Setup)** | **Complete** | Pluggable `dayvault.sources` providers (`ICloudSource`, `GooglePhotosSource`), persistent `0700` Playwright browser auth (`gphotos-auth`, `gphotos-discover`), source-aware SQLite tracking, dashboard source controls, and one-command `./setup.sh` / `dayvault setup` onboarding. |

---

## 2. Repository Structure & Modules

### Source Package (`dayvault/`)
- [`dayvault/__init__.py`](dayvault/__init__.py) — Public package exports.
- [`dayvault/keychain.py`](dayvault/keychain.py) — macOS Keychain integration under service `DayVault` (`telegram_api_id`, `telegram_api_hash`, optional `telegram_phone`), hidden `getpass` prompting, and `mask_secret`.
- [`dayvault/session_manager.py`](dayvault/session_manager.py) — Enforces `umask 0077`, `0700` on `~/.dayvault/sessions`, and `0600` on `telegram_client.session` + SQLite journals/WAL files.
- [`dayvault/client.py`](dayvault/client.py) — `DayVaultTelegramClient` wrapper around Telethon with `CredentialSanitizingFilter` (redacts secrets and phone numbers in logs) and `MediaUploadBlockedError` guard (`allow_media_upload=False` by default).
- [`dayvault/auth.py`](dayvault/auth.py) — `run_setup_and_auth()` and `verify_connection()` for account login, `'me'` (Saved Messages) verification, and media-free connection tests.
- [`dayvault/photos.py`](dayvault/photos.py) — `ApplePhotosManager` (read-only access to `~/Pictures/Photos Library.photoslibrary`) and `compute_sha256()` for bit-exact original export verification.
- [`dayvault/sample_media.py`](dayvault/sample_media.py) — `generate_sample_mp4_video()` (AVFoundation/Quartz) and `run_discovery_and_export_test()`.
- [`dayvault/tracker.py`](dayvault/tracker.py) — `UploadTracker` SQLite ledger at `~/.dayvault/dayvault.db` (`0600` mode, WAL enabled), tracking `upload_mode`, source/delivered SHA-256, sizes, Telegram message/file IDs, and verification status. Also stores the `restores` ledger (`pending`, `completed`, `failed`) and sync sessions.
- [`dayvault/uploader.py`](dayvault/uploader.py) —
  - `UploadSession`: supports `upload_mode="preview"` (default; uses `force_document=False`, converts `.HEIC` copies via macOS `sips` to `.jpg`) and `upload_mode="document"` (`force_document=True`, bit-exact).
  - `BatchUploadSession`: grouped album uploads (`<= 10` items via `SendMultiMediaRequest`) using `UploadSession` per item.
- [`dayvault/upload_flow.py`](dayvault/upload_flow.py) — `list_recent_photos()` and `run_single_upload_test()` helper workflow.
- [`dayvault/icloud.py`](dayvault/icloud.py) — Direct iCloud Photos integration (`ICloudPhotosManager`, `ICloudZeroStorageUploader`). Streams media directly from iCloud to Telegram Saved Messages, verifying SHA-256 and immediately wiping local transient files to ensure **0 MB permanent Mac storage**. Supports progress callbacks, cooperative cancellation, cleanup verification, and optional delivery verification.
- [`dayvault/coordinator.py`](dayvault/coordinator.py) — `DayVaultEngine` (single persistent client/manager adapter) and `SyncCoordinator` (single-session orchestration, retries, pause/resume/cancel, environment guards, reports, notifications).
- [`dayvault/restore.py`](dayvault/restore.py) — `RestoreService` (single-flight restore), filename selection and conflict-safe numbering, atomic hard-link finalization, hash verification, temp-file cleanup, ledger recording, and SSE restore events.
- [`dayvault/scheduler.py`](dayvault/scheduler.py) — `compute_next_run()` and `Scheduler` background loop with catch-up, wake-on-settings-change, and no-overlap guarantees.
- [`dayvault/web_server.py`](dayvault/web_server.py) — Loopback-only `ThreadingHTTPServer`, REST API, SSE stream, static dashboard serving, Host/Origin/Sec-Fetch-Site validation, CSP/security headers, body limits, and `flock` single-instance lock.
- [`dayvault/settings.py`](dayvault/settings.py) — Validated persistent settings at `~/.dayvault/settings.json` with atomic writes, quarantine for corrupt files, and UI option metadata.
- [`dayvault/setup_wizard.py`](dayvault/setup_wizard.py) — Guided first-time onboarding (`dayvault setup`) for source selection, Telegram, iCloud, Google Photos, permissions audit, and dashboard/daemon launch.
- [`dayvault/sources/`](dayvault/sources/) — Pluggable media source providers (`base.py`, `icloud_source.py`, `gphotos_source.py`).
- [`dayvault/events.py`](dayvault/events.py) — Thread-safe bounded event bus, SSE formatting, heartbeat, replay, and slow-subscriber protection.
- [`dayvault/system_monitor.py`](dayvault/system_monitor.py) — `pmset` power/LPM parsing, power policy, network probe with cache, disk checks, staging status, and app-owned transient cleanup.
- [`dayvault/security.py`](dayvault/security.py) — Sanitizers, secret/phone redaction, filename safety, account masking, and loopback host checks.
- [`dayvault/notifications.py`](dayvault/notifications.py) — Argument-based `osascript` notifications with sanitized text.
- [`dayvault/daemon.py`](dayvault/daemon.py) — LaunchAgent plist generation, atomic install/uninstall, and `launchctl` status parsing.
- [`dayvault/watcher.py`](dayvault/watcher.py) — Kernel-level macOS `kqueue` reactive WAL listener (`Photos.sqlite-wal`) with sliding window debounce.
- [`dayvault/metadata.py`](dayvault/metadata.py) — Gallery metadata extraction (osxphotos → EXIF/ImageIO → pyicloud → AVFoundation), timezone-aware capture grouping, `asset_meta`/`asset_tags`/FTS5 ingest, thumbnail generation.
- [`dayvault/thumbs.py`](dayvault/thumbs.py) — `ThumbStore` (~/.dayvault/thumbs.db, ~300 px WebP/JPEG), placeholder generation, `thumbs_path()`.
- [`dayvault/gallery.py`](dayvault/gallery.py) — `GalleryRepository`: read-only SQLite queries for timeline/heatmap/assets/detail/places/suggest with keyset pagination.
- [`dayvault/preview.py`](dayvault/preview.py) — LRU `PreviewCache` (`~/.dayvault/cache/`, configurable cap, mode 0700), 2048 px HEIC→JPEG conversion, recursive purge/stats/clear.
- [`dayvault/fetch.py`](dayvault/fetch.py) — `MediaFetcher`: bounded (3-concurrent), single-flight on-demand Telegram downloads into `<cache>/media/` with FloodWait surfacing and Live Photo companion fetches.
- [`dayvault/backfill.py`](dayvault/backfill.py) — `BackfillRunner`: resumable/idempotent metadata + thumbnail backfill with power/network/cancel guards and SSE progress.
- [`dayvault/demo.py`](dayvault/demo.py) — Isolated synthetic gallery (`gallery-demo`, `web --demo`) with its own DB, thumbs, media, settings, staging, and cache.
- [`dayvault/static/`](dayvault/static/) — Vanilla `index.html`, `style.css`, `app.js`, `favicon.svg`, plus gallery assets (`gallery.css`, `gallery.js`, `gallery-timeline.js`, `gallery-lightbox.js`); no CDN, npm, or build step.
- [`dayvault/cli.py`](dayvault/cli.py) — CLI entrypoint `dayvault` with subcommands: `setup`, `auth`, `test`, `audit`, `set-credentials`, `status`, `clear-credentials`, `photos-discover`, `photos-export-test`, `icloud-auth`, `icloud-discover`, `icloud-stream`, `gphotos-auth`, `gphotos-discover`, `web`, `gallery-demo`, `backfill-metadata`, `cache-clear`, `install-daemon`, `uninstall-daemon`, `daemon-status`, `restore`, `restore-list`.

### Automated Tests (`tests/`)

All tests use mocks for Keychain/network/system operations so real credentials and user data are never touched:
- `tests/test_auth_flow.py`
- `tests/test_client_security.py`
- `tests/test_keychain.py`
- `tests/test_photos_discovery.py`
- `tests/test_watcher.py`
- `tests/test_session_manager.py`
- `tests/test_uploader_and_tracker.py`
- `tests/test_icloud.py`
- `tests/test_icloud_cleanup.py`
- `tests/test_coordinator.py`
- `tests/test_scheduler.py`
- `tests/test_web_server.py`
- `tests/test_daemon.py`
- `tests/test_events.py`
- `tests/test_settings.py`
- `tests/test_system_monitor.py`
- `tests/test_security.py`
- `tests/test_tracker_extended.py`
- `tests/test_restore.py`
- `tests/test_gallery_metadata.py`
- `tests/test_gallery_demo.py`
- `tests/test_gallery_api.py`
- `tests/test_gallery_fetch.py`
- `tests/test_gallery_backfill.py`
- `tests/test_gphotos_source.py`
- `tests/test_setup_wizard.py`
- `tests/test_video_thumbnails.py`

### Environment Dependencies
Configured in [`pyproject.toml`](pyproject.toml) and [`requirements.txt`](requirements.txt):
`telethon`, `keyring`, `osxphotos`, `pillow`, `hachoir`, `pyicloud`, `playwright`, `requests`.

---

## 3. Storage & Configuration Architecture (`~/.dayvault/`)

- **macOS Keychain (Service `DayVault`):**
  - `telegram_api_id`: stored securely in Keychain
  - `telegram_api_hash`: stored securely in Keychain
- **Telegram Session:**
  - Destination: Saved Messages (`'me'`)
  - Session path: `~/.dayvault/sessions/telegram_client.session` (enforced `0700` dir, `0600` file)
- **SQLite Database:** `~/.dayvault/dayvault.db` (enforced `0600` file)
- **Settings:** `~/.dayvault/settings.json` (enforced `0600` file)

---

## 4. Key Empirical Findings

1. **Preview mode (`force_document=False`)** displays photos inline in Saved Messages:
   - Telegram's `InputMediaUploadedPhoto` does not accept raw `.HEIC` bytes; converting `.HEIC` → `.JPG` via `sips` is required for inline preview.
   - Telegram servers recompress photo previews, strip EXIF metadata, cap larger photos at `2560px`.
2. **Document mode (`force_document=True`)** preserves exact bytes and EXIF (`SHA-256` bit-identical), rendered as a file attachment.

---

## 5. Safeguards Enforced

- `DayVaultTelegramClient(allow_media_upload=False)` blocks unapproved `send_file()` calls (`MediaUploadBlockedError`); the sync engine constructs it with uploads explicitly enabled.
- Automatic scheduling: **DISABLED by default** (`auto_sync_enabled=false`). The user must enable it explicitly.
- Sync sessions are single-flight: manual, scheduled, and retry runs can never overlap.
- Transient cleanup removes only app-owned `transient_*` and `verification/verify_*` files.
- Every transient file is deleted in a `finally` block and the deletion is verified and recorded in SQLite.
- The dashboard binds only to `127.0.0.1` and validates Host, Origin, and Sec-Fetch-Site headers.
- Apple credentials are never accepted by the web app; iCloud authentication is terminal-only.
- Photos library is accessed strictly **read-only**.

---

## 6. Quick Reference Commands

```bash
# Check Keychain & session permission health
dayvault status

# Verify Telegram auth, Saved Messages, and media upload guard
dayvault audit

# Run the local dashboard + scheduler
dayvault web

# LaunchAgent management
dayvault daemon-status
dayvault install-daemon
dayvault uninstall-daemon

# Scan Apple Photos library counts/formats
dayvault photos-discover

# Gallery: build the synthetic demo dataset and serve it
dayvault gallery-demo [--count 5000]
dayvault web --demo

# Gallery: index metadata + thumbnails for older uploads (resumable)
dayvault backfill-metadata [--limit 200] [--redownload] [--json]

# Gallery: wipe rebuildable caches (thumbs.db + preview/media LRU cache)
dayvault cache-clear

# Restore a backup and inspect the restore ledger
dayvault restore <ledger-id-or-asset-uuid>
dayvault restore-list

# Run automated unit tests
pytest tests/ -q
```
