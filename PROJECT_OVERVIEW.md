# DayVault: Comprehensive Technical Architecture & Project Guide

> **A zero-storage, privacy-hardened personal media backup and cold storage engine that leverages Telegram's cloud infrastructure to archive Apple iCloud Photos and Google Photos with zero persistent local disk consumption.**

---

## 1. Executive Summary & Core Mission

### The Problem
* **The iCloud Storage Trap:** High-resolution iPhone photos and 4K 60fps HDR videos rapidly fill the 5 GB free iCloud tier. Users are pushed into recurring monthly subscriptions (\$2.99–\$9.99+/month) or forced to buy expensive Mac SSD upgrades.
* **Storage Duplication:** Conventional backup tools mirror entire libraries into local folders or external drives, consuming double the local disk space.
* **Broken Live Photos:** Cloud storage providers and custom scripts routinely break Apple Live Photos—either uploading only the still image (destroying sound and motion) or decoupling the video into an unlinked orphan file that iOS no longer recognizes.
* **CPU Drain from Polling:** Standard background backup utilities use polling timers (running every few minutes) to scan directories, wasting battery and CPU cycles.

### The DayVault Solution
DayVault acts as an **intelligent, zero-storage conveyor belt**:
1. It streams media directly from **Apple iCloud** or local **Apple Photos** into a temporary, isolated staging buffer.
2. It processes the asset (HEIC preview generation, AVFoundation MOV-to-MP4 transcoding, Live Photo pairing).
3. It securely delivers the asset to Telegram’s cloud infrastructure (**Saved Messages** or private storage pools).
4. **Zero Persistent Storage:** The exact millisecond Telegram confirms delivery, DayVault wipes the temporary file from the Mac and cryptographically audits the cleanup in SQLite.
5. **Native Live Photo Twin Reassembly:** Preserves both components of Apple Live Photos and re-attaches Apple's internal Content Identifier UUID upon restore.
6. **Kernel-Level Reactive Sniffing:** Listens to Apple Photos' internal SQLite WAL using macOS kernel `kqueue` notifications—consuming **0.0% CPU when idle**.

---

## 2. Core Invariants & Security Posture

| Invariant | Guarantee | Enforcement Mechanism |
|---|---|---|
| **Zero Persistent Mac Storage** | No media is ever hoarded on the Mac SSD. Staging disk usage is always net 0 MB. | Transient files (`transient_*`) written to `~/.dayvault/staging` are purged inside strict `finally` blocks; deletion is verified via `os.path.exists()` and logged in SQLite. |
| **Zero iPhone Storage Impact** | iPhone does not run background tasks, store extra files, or drain battery. | DayVault runs strictly on macOS. Users can safely enable *"Optimize iPhone Storage"* knowing original quality is archived. |
| **macOS Keychain Isolation** | Telegram and Apple credentials are never written to plain-text configuration files or source code. | Stored exclusively in macOS Keychain under service name `DayVault` (`telegram_api_id`, `telegram_api_hash`, `apple_id`, `apple_password`). Masked interactive `getpass` input. |
| **Least-Privilege File Permissions** | Local databases and session tokens are protected against local unauthorized processes. | Process sets `umask 0077`. Session directory is mode `0700` (`drwx------`); session files, SQLite DBs, and settings are enforced to mode `0600` (`-rw-------`). |
| **Media Upload Guard** | Diagnostic and testing operations cannot accidentally transmit media. | `DayVaultTelegramClient(allow_media_upload=False)` raises `MediaUploadBlockedError` on any attempt to upload media unless explicitly overridden by the sync coordinator. |
| **Loopback-Only Dashboard** | The dashboard cannot be accessed from the local network or hijacked via the web. | Web server binds exclusively to `127.0.0.1`. Requests enforce strict `Host`, `Origin`, and `Sec-Fetch-Site` validation to defeat DNS rebinding and CSRF. Strict CSP headers. |
| **Conflict-Safe Atomic Restore** | Restoring an asset never overwrites an existing user file. | Downloads to hidden `.part` file, verifies SHA-256, and links atomically with conflict numbering (`IMG_0001 (1).jpg`). |

---

## 3. Technology Stack & Dependencies

```
┌────────────────────────────────────────────────────────────────────────┐
│                          DAYVAULT TECH STACK                           │
├────────────────────────────────────────────────────────────────────────┤
│ LANGUAGE & RUNTIME     │ Python 3.10+ (CI tested on 3.11 & 3.13 macOS)│
│ TELEGRAM ENGINE        │ Telethon (MTProto v2.0), Cryptography, PyAES  │
│ APPLE & GOOGLE HOOKS   │ osxphotos, pyicloud, makelive, Playwright     │
│ HARDWARE ACCELERATION  │ pyobjc-framework-AVFoundation (VideoToolbox)  │
│ KERNEL REACTIVE WATCH  │ select.kqueue (KQ_FILTER_VNODE), CoreServices  │
│ LOCAL DATABASE         │ SQLite 3 (WAL mode, parameterized, RLock)     │
│ WEB SERVICE            │ ThreadingHTTPServer (Stdlib loopback HTTP/SSE)│
│ FRONTEND MOTION UI     │ Vanilla HTML5, CSS3 Tokens, ES6+ (No npm/CDN) │
│ DAEMON & SCHEDULING    │ macOS launchd LaunchAgent, catch-up scheduler  │
│ SYSTEM TELEMETRY       │ macOS pmset (power/battery/LPM), psutil       │
│ TESTING FRAMEWORK      │ pytest, pytest-asyncio, unittest.mock (335/335)│
└────────────────────────────────────────────────────────────────────────┘
```

### Detailed Component Roles:
* **`telethon` (v1.45+):** High-level asyncio MTProto library used to authenticate with Telegram, upload media attachments, manage file chunks, and pull downloads.
* **`pyicloud` (v2026.11+):** Direct CloudKit client used to discover and stream assets straight from Apple's iCloud servers without triggering local Mac Photos downloads.
* **`osxphotos` (v0.78+):** Read-only inspection engine for macOS `~/Pictures/Photos Library.photoslibrary` databases.
* **`makelive` (v0.7+):** Low-level QuickTime metadata manipulator used to read and write Apple's `com.apple.quicktime.content.identifier` tag into `.HEIC` MakerNotes and `.MOV` tracks.
* **`AVFoundation` / `VideoToolbox` (Apple Silicon Media Engine):** Transcodes QuickTime `.MOV` containers into streamable H.264/AAC `.MP4` files using the hardware media engine on M1/M2/M3/M4 Macs.
* **`select.kqueue`:** Native BSD kernel event notification mechanism used to monitor `Photos.sqlite-wal` for atomic commits.
* **`keyring` (macOS Keychain):** Interacts with Apple's `Security.framework` to securely store API hashes and passwords.

---

## 4. End-to-End System Architecture

```mermaid
flowchart TD
    subgraph Apple Sources
        ICloud[iCloud Photos CloudKit]
        MacPhotos[Apple Photos Library\n~/Pictures/Photos Library.photoslibrary]
        WALFile[Photos.sqlite-wal]
    end

    subgraph Reactive Engine
        WALFile -.->|Kernel vnode event| KQueue[macOS kqueue Listener\ndayvault.watcher]
        KQueue -->|5s Sliding Debounce| Coordinator[Sync Coordinator\ndayvault.coordinator]
    end

    subgraph Processing Pipeline (Transient Staging)
        ICloud -->|Direct Stream| StagingStill[transient_still_*.heic]
        ICloud -->|Companion Stream| StagingMotion[transient_motion_*.mov]
        MacPhotos -->|Bit-Exact Copy| StagingStill
        MacPhotos -->|Twin Companion| StagingMotion
        
        StagingStill --> MakeLiveCheck[makelive.live_id\nRead Content ID]
        StagingMotion --> AVFoundation[AVFoundation Transcode\nMOV ➔ MP4]
        AVFoundation --> ThumbGen[AVAssetImageGenerator\n320x320 Thumbnail]
    end

    subgraph Telegram Cloud
        StagingStill -->|Photo or Document| TGPhoto[Telegram Msg #1\nStill Image]
        ThumbGen -.-> TGVideo
        AVFoundation -->|Supports Streaming| TGVideo[Telegram Msg #2\nMotion Video]
    end

    subgraph Ledger & Lifecycle
        TGPhoto & TGVideo --> Ledger[(SQLite Ledger\ndayvault.db\nWAL Mode)]
        Ledger --> ZeroStoragePurge[Zero-Storage Purge\nUnlink all transient files]
    end

    subgraph Local Control
        WebUI[Dashboard at 127.0.0.1:8080\nNothing OS × Apple UI] <-->|REST & SSE| Coordinator
        CLI[dayvault CLI] <--> Coordinator
    end
```

---

## 5. Subsystem Deep Dive & Feature Walkthrough

### Phase 1: Authentication & Credential Hardening
* **macOS Keychain Storage:** Prompts privately for Telegram `api_id` and `api_hash` using masked fields (`getpass`) and saves them to Keychain.
* **Sanitizing Log Filters:** All loggers attach a `CredentialSanitizingFilter` that automatically masks phone numbers, API hashes, session tokens, and Apple passwords with `****`.
* **Restrictive Permissions:** Enforces `0700` directory and `0600` file permissions on `~/.dayvault/sessions/telegram_client.session` and SQLite WAL files.

### Phase 2: Dual Upload Modes & Streaming Media
* **Document Mode (`force_document=True`):** Bit-exact, untouched original export. Computes source SHA-256 and preserves all EXIF, GPS, and color profiles.
* **Preview Mode (`force_document=False`):** Converts `.HEIC` to `.JPG` via `sips`/Pillow for inline preview in Telegram Saved Messages.
* **Hardware-Accelerated Video Streaming:** Transcodes iPhone `.MOV` files to `.MP4` via AVFoundation (`AVAssetExportSession`) with `supports_streaming=True` and generates custom upright video thumbnails via `AVAssetImageGenerator`.
* **Direct iCloud Streaming:** Streams files in 1 MB chunks from iCloud directly into a transient staging file, computing SHA-256 on the fly, uploading to Telegram, and immediately purging the transient file.

### Phase 3: Autonomous Orchestration & Local Dashboard
* **Sync Coordinator (`dayvault/coordinator.py`):** Single-session lock ensuring scheduled, manual, and retry runs never collide. Built-in `FloodWait` handling with jitter, exponential backoff, cooperative cancellation, and preflight authentication checks.
* **Autonomous Scheduler (`dayvault/scheduler.py`):** Supports `realtime` (60s), `hourly`, `every_6h`, `every_12h`, `daily_02`, `daily_08`, `continuous`, and `disabled`. Features catch-up logic when waking from Mac sleep.
* **System & Power Guards (`dayvault/system_monitor.py`):** Parses macOS `pmset`. Pauses synchronization on battery low threshold (<20%), Low Power Mode, offline network, or low disk space.
* **Loopback Dashboard (`dayvault/web_server.py`, `dayvault/static/`):** Served at `http://127.0.0.1:8080` with Server-Sent Events (SSE) live telemetry. Built using a **Nothing OS × Apple** design language with modular CSS motion tokens, spring physics, and zero build steps.
* **LaunchAgent Autostart (`dayvault/daemon.py`):** Explicitly installs a macOS user agent (`com.dayvault.web`) into `~/Library/LaunchAgents/` with mode `0600`.

### Phase 4: Verified Restore & Export Engine
* **Single-Flight Restore (`dayvault/restore.py`):** Downloads backed-up media from Telegram back to disk (`~/Downloads/DayVault Restore`).
* **Safe Atomic Finalization:** Streams chunks into a hidden `.dayvault-restore-*.part` file, verifies SHA-256 against the SQLite ledger, and finalizes with an atomic hard link (`os.link`). Existing user files are never overwritten; conflicts are numbered (`IMG_0001 (1).jpg`).
* **Audit Ledger:** Every restore attempt records `pending`, `completed`, or `failed` with transferred bytes and hash verification in the `restores` table.

### Phase 5: Apple Deep Hooks (WAL Sniffing & Live Photos)
* **Kernel-Level Reactive WAL Watcher (`dayvault/watcher.py`):** Attaches a BSD `kqueue` vnode listener to `~/Pictures/Photos Library.photoslibrary/database/Photos.sqlite-wal`. Detects background photo syncs from iCloud with **0.0% CPU usage while idle**. Coalesces rapid photo bursts using a 5-second sliding debounce window.
* **Apple Live Photo Twin Pairing (`makelive`):**
  * Discovers Live Photos in Apple Photos and iCloud.
  * Streams both the still image (`.HEIC`) and motion video (`.MOV`).
  * Links both Telegram message IDs in SQLite under the same asset UUID.
  * On restore, downloads both assets and runs `makelive.make_live_photo()` to re-inject the Apple Content Identifier UUID, restoring interactive motion and sound in macOS and iOS.
* **Dashboard Badging:** Shows red `LIVE` badges in the ledger table and adds a real-time reactive watcher status card in the telemetry sidebar.

### Phase 6: Date-Organized Gallery (SQLite-First Photo Browser)
* **SQLite-Only Browsing (`dayvault/gallery.py`, `dayvault/metadata.py`, `dayvault/thumbs.py`):** The timeline, heatmap, day-grouped grid, places, suggestions, and detail views read only the local SQLite ledger (`asset_meta` / `asset_tags` / FTS5) and `~/.dayvault/thumbs.db` (~300 px WebP/JPEG). Keyset pagination on `(taken_at_utc, asset_id)` — never `OFFSET`.
* **On-Demand Telegram Streaming (`dayvault/fetch.py`):** The only gallery path that touches the network. `MediaFetcher` downloads preview/motion/original bytes into `<cache>/media/` (mode `0600`) with a 3-download semaphore, single flight per asset, FloodWait surfacing, and Live Photo companion fetches. Served back with Range support; originals are never re-downloaded for repeated views.
* **LRU Preview Cache (`dayvault/preview.py`):** HEIC/RAW/TIFF → 2048 px JPEG via `sips`/ImageIO into `~/.dayvault/cache/` (default 500 MB, setting-configurable, purged to cap, mode `0700`). Both persistent stores are rebuildable and reported by `dayvault status`.
* **Metadata Backfill (`dayvault/backfill.py`):** `dayvault backfill-metadata [--limit N] [--redownload]` is resumable and idempotent, respects busy-check / battery / network / cancellation guards, tracks `meta_version`, and streams progress over SSE. `dayvault cache-clear` wipes the rebuildable stores.
* **Frontend (`gallery.css`, `gallery.js`, `gallery-lightbox.js`, `gallery-timeline.js`):** Sticky day sections, year/month scrubber, heatmap, debounced search with suggestion chips, places view, multi-select bulk restore, and a lightbox with keyboard/swipe/zoom and an EXIF info panel. Dark-first/light theme, reduced-motion support, and lazy loading via IntersectionObserver. Read-only except restore, with a `403` demo guard.
* **Demo Isolation (`dayvault/demo.py`):** `gallery-demo` + `web --demo` generate and serve 5,000 synthetic assets under `~/.dayvault/demo/` with their own DB, thumbs, media, settings, staging, and cache — no real ledger or Telegram access.

---

## 6. Repository Layout & Module Guide

```
DayVault/
├── dayvault/                     # Core Python Package
│   ├── __init__.py               # Package metadata and public exports
│   ├── __main__.py               # python -m dayvault entrypoint
│   ├── auth.py                   # Telegram authentication & Saved Messages ping
│   ├── backfill.py               # Resumable metadata/thumbnail backfill runner
│   ├── cli.py                    # Command-line interface parser and commands
│   ├── client.py                 # Telethon wrapper with MediaUploadBlockedError guard
│   ├── coordinator.py            # SyncCoordinator (session lock, retries, guards)
│   ├── daemon.py                 # macOS LaunchAgent plist manager
│   ├── demo.py                   # Isolated synthetic gallery (gallery-demo, web --demo)
│   ├── events.py                 # Bounded thread-safe EventBus with SSE support
│   ├── fetch.py                  # On-demand Telegram MediaFetcher (3-concurrent, single-flight)
│   ├── gallery.py                # GalleryRepository (SQLite-only read queries, keyset pagination)
│   ├── icloud.py                 # Direct iCloud CloudKit streaming engine
│   ├── keychain.py               # macOS Keychain integration under service 'DayVault'
│   ├── metadata.py               # Metadata extraction, timezone grouping, asset_meta ingest
│   ├── notifications.py          # Native macOS osascript notification dispatcher
│   ├── photos.py                 # Read-only Apple Photos library discovery (osxphotos)
│   ├── preview.py                # LRU PreviewCache (2048px HEIC→JPEG, cap/purge/clear)
│   ├── restore.py                # RestoreService with atomic hardlinks & SHA-256 verify
│   ├── sample_media.py           # Synthetic video & asset generation for testing
│   ├── scheduler.py              # Autonomous scheduler loop with catch-up
│   ├── security.py               # Masking, sanitization, location redaction, host checks
│   ├── session_manager.py        # Strict 0700/0600 directory & file permission auditor
│   ├── settings.py               # Persistent atomic settings (~/.dayvault/settings.json)
│   ├── setup_wizard.py           # Interactive first-time onboarding (`dayvault setup`)
│   ├── sources/                  # Pluggable cloud sources (base, icloud_source, gphotos_source)
│   ├── system_monitor.py         # macOS pmset power, network, disk, and cleanup monitor
│   ├── thumbs.py                 # ThumbStore (~300px WebP/JPEG, ~/.dayvault/thumbs.db)
│   ├── tracker.py                # SQLite ledger (~/.dayvault/dayvault.db, WAL enabled)
│   ├── uploader.py               # UploadSession, AVFoundation MOV->MP4, Batch albums
│   ├── watcher.py                # macOS kqueue reactive WAL listener with debounce
│   ├── web_server.py             # Loopback-only ThreadingHTTPServer & REST API
│   └── static/                   # "Nothing OS × Apple" Dashboard (Zero npm/build)
│       ├── index.html            # Semantic accessible single-page layout
│       ├── style.css             # Design tokens, dot-matrix, responsive layout
│       ├── app.js                # SSE client, REST API controller, table renderer
│       ├── favicon.svg           # Vector icon
│       ├── gallery.css           # Gallery grid, heatmap, lightbox, places styles
│       ├── gallery.js            # Gallery controller: filters, search, selection, restore
│       ├── gallery-timeline.js   # Day grouping, heatmap, lazy image loader, helpers
│       ├── gallery-lightbox.js   # Lightbox: keyboard/swipe/zoom, info panel, fetch UI
│       ├── motion-tokens.css     # Spring timing, durations, easing curves
│       ├── motion-components.css # Drawer, modal, badge, and skeleton transitions
│       ├── motion-responsive.css # Touch, hover, and prefers-reduced-motion queries
│       ├── motion-engine.js      # Global DayVaultMotion controller
│       ├── motion-interactions.js# Button spring press & interactive feedback
│       ├── motion-scroll.js      # IntersectionObserver reveal triggers
│       ├── motion-navigation.js  # Accessible drawer and modal transitions
│       └── motion-feedback.js    # Staggered table reveals and status toast alerts
├── tests/                        # Automated Test Suite (335 tests)
│   ├── test_auth_flow.py         # Telegram auth and connection verification tests
│   ├── test_client_security.py   # Upload guard and permission tests
│   ├── test_coordinator.py       # Sync orchestration, retry, and guard tests
│   ├── test_daemon.py            # Launchctl plist generation and status tests
│   ├── test_events.py            # SSE bus, replay buffer, and formatting tests
│   ├── test_gallery_api.py       # Gallery REST endpoints, keyset pagination, CSP tests
│   ├── test_gallery_backfill.py  # Backfill runner, guards, log redaction tests
│   ├── test_gallery_demo.py      # Demo dataset generation and isolation tests
│   ├── test_gallery_fetch.py     # MediaFetcher, FloodWait, 202 fetch + Range tests
│   ├── test_gallery_metadata.py  # Metadata extraction, timezone, thumbs, schema tests
│   ├── test_icloud.py            # iCloud connection and media discovery tests
│   ├── test_icloud_cleanup.py    # Zero-storage transient file cleanup guarantees
│   ├── test_keychain.py          # Keychain read/write/masking tests
│   ├── test_photos_discovery.py  # Apple Photos inspection and Live Photo export tests
│   ├── test_restore.py           # RestoreService conflict naming and Live re-bind tests
│   ├── test_scheduler.py         # Autonomous schedule calculation tests
│   ├── test_security.py          # Redaction, host validation, and sanitizer tests
│   ├── test_session_manager.py   # 0700/0600 permission audit tests
│   ├── test_settings.py          # Atomic settings persistence and quarantine tests
│   ├── test_system_monitor.py    # pmset parsing and storage margin tests
│   ├── test_tracker_extended.py  # SQLite ledger migrations and Live Photo twin tests
│   ├── test_uploader_and_tracker.py # Single/batch upload and Live Photo twin uploads
│   ├── test_watcher.py           # Kernel kqueue WAL write detection and debounce tests
│   └── test_web_server.py        # Web server REST endpoints, headers, and SSE tests
├── DAYVAULT_PROGRESS.md          # Project progress & architecture summary (v0.4.0)
├── README.md                     # Quickstart documentation
└── pyproject.toml                # Project metadata and dependencies
```

---

## 7. Storage & Configuration Architecture (`~/.dayvault/`)

All DayVault application data resides in a private directory inside the user's home folder:

```
~/.dayvault/
├── dayvault.db               # SQLite ledger (mode 0600, WAL enabled)
├── dayvault.db-wal           # SQLite Write-Ahead Log
├── dayvault.db-shm           # SQLite Shared Memory
├── settings.json             # Atomic configuration store (mode 0600)
├── thumbs.db                 # Gallery thumbnail store (rebuildable, mode 0600)
├── cache/                    # Gallery LRU preview + media cache (mode 0700)
│   ├── *.jpg                 # Generated 2048px previews
│   └── media/                # On-demand Telegram downloads (mode 0600)
├── web.lock                  # flock single-instance lock file
├── logs/                     # Daemon execution logs (when running under launchd)
│   ├── web.out.log
│   └── web.err.log
├── sessions/                 # Mode 0700 private session directory
│   ├── telegram_client.session (mode 0600 Telethon MTProto authentication token)
│   └── icloud/               # Mode 0700 pyicloud cookies and session tokens
└── staging/                  # Mode 0700 transient buffer (guaranteed 0 MB when idle)
```

`thumbs.db` and `cache/` are the only new persistent media stores. Both are
disposable and rebuildable (`dayvault backfill-metadata` regenerates
thumbnails, `dayvault cache-clear` wipes them) and both are reported by
`dayvault status`. Demo mode keeps its own copies under `~/.dayvault/demo/`.

---

## 8. Command-Line Reference

```bash
# 1. Inspect security, Keychain, and session permission health
dayvault status

# 2. Authenticate Telegram account and verify Saved Messages
dayvault auth

# 3. Test connection without uploading any media
dayvault test
dayvault test --ping

# 4. Authenticate Apple iCloud (handles Apple ID 2FA interactively)
dayvault icloud-auth

# 5. Discover media in Apple Photos or iCloud without downloading
dayvault photos-discover
dayvault icloud-discover

# 6. Run the local web dashboard + scheduler + reactive watcher
dayvault web [--port 8080] [--no-scheduler]

# 6b. Gallery: build the synthetic demo dataset, serve it, index, or wipe caches
dayvault gallery-demo [--count 5000] [--force]
dayvault web --demo [--port 8080]
dayvault backfill-metadata [--limit 200] [--redownload] [--json]
dayvault cache-clear

# 7. Install/Manage the macOS LaunchAgent background daemon
dayvault install-daemon [--port 8080]
dayvault daemon-status
dayvault uninstall-daemon

# 8. Restore an asset from Telegram back to local disk
dayvault restore <ledger-id-or-asset-uuid> [--dest ~/Desktop]
dayvault restore-list [--page 1] [--limit 50]

# 9. Run the automated test suite
pytest tests/ -q
```

---

## 9. Quality Assurance & Test Verification

All network calls (Telegram MTProto, iCloud CloudKit, macOS Keychain, and LaunchAgent services) are mocked in the test suite so tests execute in **isolated hermetic sandbox environments** without requiring network connectivity or touching real user credentials.

```bash
$ .venv/bin/pytest tests/ -q
335 passed in 31.78s
```

---

## 10. Future Architectural Roadmap

1. **Bidirectional Telegram Bot Controller (C2):** Securely manage DayVault, request backups, and fetch original files on-the-go from your iPhone using authenticated Telegram bot commands (`/status`, `/backup_now`, `/fetch <id>`).
2. **Zero-Knowledge Client-Side E2EE:** Encrypt files in streaming 64 KB AEAD chunks using **ChaCha20-Poly1305** and Argon2id key derivation before uploading to Telegram.
3. **Local Neural Search (Apple Silicon CoreML / CLIP):** Extract 512-dimensional vector embeddings on the Mac's Neural Engine (NPU) before transient purge, enabling offline natural language photo search (*"passport"*, *"sunset"*, *"receipt"*) in SQLite.
4. **Native macOS Finder Drive (macFUSE / FileProvider):** Mount DayVault as a native virtual drive in macOS Finder with on-demand MTProto byte-range streaming.
