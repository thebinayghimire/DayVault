# DayVault — Project Conservation & Session Handoff

**Last Updated:** 2026-11-14  
**Workspace:** `/Users/user/Documents/Projects/DayVault`  
**Git Branch:** `main`  
**Test Suite:** `29/29` passing (`.venv/bin/pytest tests/ -v`)

---

## 1. Current Status Overview

| Phase / Component | Status | Notes |
|---|---|---|
| **Phase 1: macOS Keychain & Telethon Auth** | **Complete** | Credentials stored in macOS Keychain (`DayVault`), `0700`/`0600` session locked down, Saved Messages verified. |
| **Apple Photos Discovery & Bit-Exact Export** | **Complete** | Read-only SQLite + `osxphotos` inspection and SHA-256 verified exports working. |
| **Phase 2: Single Photo Upload (`document` mode)** | **Complete** | `IMG_1633.HEIC` uploaded & verified bit-for-bit (`Msg ID: 10915`). |
| **Phase 2: Single Photo Upload (`preview` mode)** | **Complete** | `IMG_1633.HEIC` converted via `sips` & uploaded as inline photo preview (`Msg ID: 10916`). |
| **Phase 2: Multi-Photo Album Upload (`preview`)** | **Complete** | 5 photos uploaded together in one grouped album (`Msg IDs: 10917–10921`, `grouped_id: 14355294675181509`). |
| **Phase 2: Real iPhone Video Test** | **Complete** | `IMG_2255.MOV` (23.44 MB, 4K 3840x2160, 6s) streamed from iCloud to Telegram (`Msg ID: 10923`), with `supports_streaming=True`, exact size match (24,573,848 B), and **0 MB permanent Mac storage** (transient buffer purged). |
| **Direct iCloud-to-Telegram Pipeline (Zero Mac Storage)** | **Complete** | Implemented `dayvault.icloud` with `pyicloud`: streams 1 asset at a time from iCloud, uploads to Telegram, and immediately deletes transient file. **0 MB permanent Mac storage.** |
| **Production CLI (`sync` / `cleanup`) & Scheduling** | **Not Started** | Intentionally deferred; auto-scheduling and remote auto-deletion remain **DISABLED**. |

---

## 2. Repository Structure & Modules

### Source Package (`dayvault/`)
- [`dayvault/__init__.py`](file:///Users/user/Documents/Projects/DayVault/dayvault/__init__.py) — Public package exports.
- [`dayvault/keychain.py`](file:///Users/user/Documents/Projects/DayVault/dayvault/keychain.py) — macOS Keychain integration under service `DayVault` (`telegram_api_id`, `telegram_api_hash`, optional `telegram_phone`), hidden `getpass` prompting, and `mask_secret`.
- [`dayvault/session_manager.py`](file:///Users/user/Documents/Projects/DayVault/dayvault/session_manager.py) — Enforces `umask 0077`, `0700` on `~/.dayvault/sessions`, and `0600` on `telegram_client.session` + SQLite journals/WAL files.
- [`dayvault/client.py`](file:///Users/user/Documents/Projects/DayVault/dayvault/client.py) — `DayVaultTelegramClient` wrapper around Telethon with `CredentialSanitizingFilter` (redacts secrets and phone numbers in logs) and `MediaUploadBlockedError` guard (`allow_media_upload=False` by default).
- [`dayvault/auth.py`](file:///Users/user/Documents/Projects/DayVault/dayvault/auth.py) — `run_setup_and_auth()` and `verify_connection()` for account login, `'me'` (Saved Messages) verification, and media-free connection tests.
- [`dayvault/photos.py`](file:///Users/user/Documents/Projects/DayVault/dayvault/photos.py) — `ApplePhotosManager` (read-only access to `~/Pictures/Photos Library.photoslibrary`) and `compute_sha256()` for bit-exact original export verification.
- [`dayvault/sample_media.py`](file:///Users/user/Documents/Projects/DayVault/dayvault/sample_media.py) — `generate_sample_mp4_video()` (AVFoundation/Quartz) and `run_discovery_and_export_test()`. *(Note: generated MP4 is only for pipeline checks, not real iPhone video validation.)*
- [`dayvault/tracker.py`](file:///Users/user/Documents/Projects/DayVault/dayvault/tracker.py) — `UploadTracker` SQLite ledger at `~/.dayvault/dayvault.db` (`0600` mode, WAL enabled), tracking `upload_mode`, source/delivered SHA-256, sizes, Telegram message/file IDs, and verification status.
- [`dayvault/uploader.py`](file:///Users/user/Documents/Projects/DayVault/dayvault/uploader.py) —
  - `UploadSession`: supports `upload_mode="preview"` (default; uses `force_document=False`, converts `.HEIC` copies via macOS `sips` to `.jpg`) and `upload_mode="document"` (`force_document=True`, bit-exact).
  - `BatchUploadSession`: grouped album uploads (`<= 10` items via `SendMultiMediaRequest`) using `UploadSession` per item.
- [`dayvault/upload_flow.py`](file:///Users/user/Documents/Projects/DayVault/dayvault/upload_flow.py) — `list_recent_photos()` and `run_single_upload_test()` helper workflow.
- [`dayvault/icloud.py`](file:///Users/user/Documents/Projects/DayVault/dayvault/icloud.py) — Direct iCloud Photos integration (`ICloudPhotosManager`, `ICloudZeroStorageUploader`). Streams media directly from iCloud to Telegram Saved Messages, verifying SHA-256 and immediately wiping local transient files to ensure **0 MB permanent Mac storage**.
- [`dayvault/cli.py`](file:///Users/user/Documents/Projects/DayVault/dayvault/cli.py) — CLI entrypoint `dayvault` with subcommands: `auth`, `test`, `audit`, `set-credentials`, `status`, `clear-credentials`, `photos-discover`, `photos-export-test`, `icloud-auth`, `icloud-discover`, `icloud-stream`.

### Automated Tests (`tests/`)
All 29 tests use mocks for Keychain/network operations so real Keychain credentials are never modified or wiped:
- [`tests/test_auth_flow.py`](file:///Users/user/Documents/Projects/DayVault/tests/test_auth_flow.py) (2 tests)
- [`tests/test_client_security.py`](file:///Users/user/Documents/Projects/DayVault/tests/test_client_security.py) (2 tests)
- [`tests/test_keychain.py`](file:///Users/user/Documents/Projects/DayVault/tests/test_keychain.py) (6 tests — mocked keyring backend for Telegram and Apple ID)
- [`tests/test_photos_discovery.py`](file:///Users/user/Documents/Projects/DayVault/tests/test_photos_discovery.py) (4 tests)
- [`tests/test_session_manager.py`](file:///Users/user/Documents/Projects/DayVault/tests/test_session_manager.py) (2 tests)
- [`tests/test_uploader_and_tracker.py`](file:///Users/user/Documents/Projects/DayVault/tests/test_uploader_and_tracker.py) (4 tests)
- [`tests/test_icloud.py`](file:///Users/user/Documents/Projects/DayVault/tests/test_icloud.py) (9 tests — auth 2FA, discovery filtering, streaming, zero-storage guaranteed cleanup on success and failure)

### Environment Dependencies
Configured in [`pyproject.toml`](file:///Users/user/Documents/Projects/DayVault/pyproject.toml) and [`requirements.txt`](file:///Users/user/Documents/Projects/DayVault/requirements.txt), installed in `.venv/` (Python 3.15.2):
`telethon`, `keyring`, `osxphotos`, `pillow`, `hachoir` (plus `pytest` and `pytest-asyncio` in `.venv`).

---

## 3. Verified Credentials, Session & Local State (`~/.dayvault/`)

- **macOS Keychain (Service `DayVault`):**
  - `telegram_api_id`: configured (`****7146`)
  - `telegram_api_hash`: configured (`****************************6ac1`)
- **Telegram Session:**
  - Account: User ID `USER_ID` (`User`)
  - Destination: Saved Messages (`'me'`)
  - Initial connection ping: Message ID `10914`
  - Session path: `~/.dayvault/sessions/telegram_client.session` (dir `0o700`, file `0o600`)
- **SQLite Database:** `~/.dayvault/dayvault.db` (mode `0o600`)
- **Export Test Dir:** `~/.dayvault/export_test/` (`IMG_0480.PNG`, `IMG_0486.JPG`, `sample_video.mp4`)
- **Staging Dir (kept intentionally for Phase 2 inspection):** `~/.dayvault/staging/` (contains original exports + `_preview.jpg` conversions for the 6 tested photos)

---

## 4. Apple Photos Library Audit & Why No Videos Appear on Mac

### Main Library Summary (`/Users/user/Pictures/Photos Library.photoslibrary`)
- **Database Version:** `5001`
- **Total Active Items:** `316` (`230.8 MB` / `242,015,152` bytes) + `27` in Trash
- **Format Breakdown (active):** `JPG: 218`, `PNG: 55`, `HEIC: 24`, `JPEG: 19`
- **Videos (`ZKIND = 1`):** `0`
- **Live Photos:** `0`

### Root Cause for Missing iPhone Videos
- `private/com.apple.photolibraryd/cloudServiceEnableLog.plist` shows iCloud Photos (`CPL`) and `SharedAlbum` were turned on `2026-10-23` and **turned off on `2026-10-27`**.
- `ZCLOUDMASTER` has `0` rows, `ZCLOUDLOCALSTATE` is `0` across all `343` rows, and the newest asset in the library is from `2026-10-27`.
- `Syndication.photoslibrary` has `14` items and `0` videos.
- `~/Desktop`, `~/Documents`, `~/Downloads`, `~/Movies`, and `~/Pictures` currently contain `0` `.mov`, `.mp4`, or `.m4v` files.

---

## 5. Phase 2 Upload Results Recorded in SQLite (`~/.dayvault/dayvault.db`)

| ID | Filename | Mode | Msg ID | File ID | Original → Delivered Size | Original → Delivered Dims | SHA-256 Match | Status |
|---|---|---|---|---|---|---|---|---|
| `1` | `IMG_1633.HEIC` | `document` | `10915` | `6316826693940028090` | `285,178 B` → `285,178 B` | — (original `.heic`) | Yes | `verified` |
| `2` | `IMG_1633.HEIC` | `preview` | `10916` | `6316826694400021883` | `285,178 B` → `151,597 B` (`-46.8%`) | `1290×2796` → `1181×2560` | No | `verified_preview` |
| `3` | `41C65EF3-E60C-4F28-883B-6CFFCDEE2AB0.jpg` | `preview` | `10917` | `6316826694400021885` | `123,265 B` → `81,579 B` (`-33.8%`) | `765×1020` → `600×800` | No | `verified_preview` |
| `4` | `7CFC60BC-4018-4D7D-859C-5BEDA043E135.jpg` | `preview` | `10918` | `6316826694400021886` | `1,498,210 B` → `658,082 B` (`-56.1%`) | `2480×3307` → `1920×2560` | No | `verified_preview` |
| `5` | `B562CDE5-3AC8-4B87-9BC6-F08FCDAAE92C.jpg` | `preview` | `10919` | `6316826694400021887` | `1,568,287 B` → `459,848 B` (`-70.7%`) | `3840×2160` → `2560×1440` | No | `verified_preview` |
| `6` | `IMG_1631.HEIC` | `preview` | `10920` | `6316826694400021888` | `213,326 B` → `183,239 B` (`-14.1%`) | `1290×2796` → `1181×2560` | No | `verified_preview` |
| `7` | `IMG_1630.HEIC` | `preview` | `10921` | `6316826694400021889` | `1,049,616 B` → `125,357 B` (`-88.1%`) | `1290×2796` → `1181×2560` | No | `verified_preview` |

*(Rows `3–7` were sent together as a single Telegram grouped album, `grouped_id: 14355294675181509`.)*

### Key Empirical Findings
1. **Preview mode (`force_document=False`)** displays photos inline in Saved Messages, **but**:
   - Telegram's `InputMediaUploadedPhoto` does not accept raw `.HEIC` bytes; converting `.HEIC` → `.JPG` via `sips` is required for inline preview.
   - Telegram servers recompress all photo previews, strip EXIF metadata, cap larger photos at `2560px`, and downscale smaller photos (`765×1020` → `600×800`).
2. **Document mode (`force_document=True`)** preserves exact bytes and EXIF (`SHA-256` bit-identical), but renders as a file attachment.

---

## 6. Safeguards Currently Enforced

- `DayVaultTelegramClient(allow_media_upload=False)` blocks unapproved `send_file()` calls (`MediaUploadBlockedError`).
- Automatic scheduling: **DISABLED**.
- Automatic deletion / cleanup: **DISABLED**.
- Photos library is accessed strictly **read-only**.
- Temporary staging files (`~/.dayvault/staging/`) are preserved.

---

## 7. Remaining Work to Complete DayVault

1. **Real iPhone Video Test:**
   - Sync/AirDrop/import at least one real iPhone `.MOV`/`.MP4` onto this Mac.
   - Verify export, `supports_streaming=True` inline video playback, metadata (`hachoir`/AVFoundation), server recompression behavior, and `2 GB` file-size guard.
   - Update `BatchUploadSession.upload_album()` in `dayvault/uploader.py` to pass `supports_streaming=True` when videos are present in an album.
2. **Finalize Backup Policy:**
   - Decide between `preview` (compressed inline gallery), `document` (lossless archive), or hybrid (both) **before** enabling any local deletion.
3. **Production Sync Engine & CLI:**
   - Add `dayvault sync` / `dayvault upload` / `dayvault cleanup` commands to `dayvault/cli.py`.
   - Implement chunked incremental sync (skipping already-verified UUIDs in `dayvault.db`), `FloodWaitError` backoff, and staging cleanup after verification.
4. **Live Photos & Edited Assets:**
   - Define policy for `photo.path_edited` and paired Live Photo `.MOV` clips.
5. **Safe Cleanup & Optional `launchd` Scheduling:**
   - Move verified items to Photos *Recently Deleted* only after explicit confirmation / grace period.
   - Optionally configure a macOS `launchd` agent once sync + cleanup are verified.

---

## 8. Quick Resume Commands

```bash
cd /Users/user/Documents/Projects/DayVault

# Check Keychain & session permission health
.venv/bin/dayvault status

# Verify Telegram auth, Saved Messages, and media upload guard
.venv/bin/dayvault audit

# Scan Apple Photos library counts/formats
.venv/bin/dayvault photos-discover

# Run automated unit tests (safe: uses mocked Keychain)
.venv/bin/pytest tests/ -v
```
