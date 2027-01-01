# DayVault

A local-first macOS backup utility and photo gallery that backs up photos and videos from **Apple iCloud Photos**, **Google Photos**, and **USB-connected devices** to your private Telegram **Saved Messages** (`me`), with zero persistent Mac media staging, SHA-256 integrity tracking, and verified restore.

Every credential stays in your macOS Keychain (or local `0700` browser profile for Google Photos), every database and session file stays on your Mac under `~/.dayvault/`, and the built-in web dashboard binds strictly to `127.0.0.1`.

[![Tests](https://github.com/thebinayghimire/DayVault/actions/workflows/tests.yml/badge.svg)](https://github.com/thebinayghimire/DayVault/actions/workflows/tests.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![Platform: macOS](https://img.shields.io/badge/platform-macOS-lightgrey)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Version 0.4.0](https://img.shields.io/badge/version-0.4.0-green)

---

## Quickest setup (1 command, finish in browser)

Paste this single command into Terminal on macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/thebinayghimire/DayVault/main/install.sh | bash
```

The installer sets up DayVault in `~/.dayvault/app`, starts its macOS background service, and opens the dashboard. You can close Terminal after installation. DayVault starts again when you log in after a Mac restart.

1. Enter your name and connect **Apple iCloud Photos**, **Google Photos**, or both. To back up from an iPhone or camera over USB, select **USB Plug-In**.
2. Connect **Telegram** by scanning the QR code or signing in with your phone number.
3. Turn on **Auto-Backup** to back up automatically while your Mac is awake and online. With USB Plug-In selected, a backup starts when you connect your device.

**Already using DayVault?** Rerun the same command to upgrade the default GitHub installation and move a Terminal-run dashboard to the background service. Your settings, connected accounts, and backup history are preserved.

To check for new media about once a minute, choose **Near real time** under **Settings → General → Backup schedule**. New installs use this schedule by default. An upgrade keeps your saved schedule.

Run `dayvault` anytime to reopen the dashboard, or build a clickable macOS `DayVault.app` or `DayVault.dmg` with `./packaging/build_app.sh`.

---

## Try it in 60 seconds (no accounts needed)

Want to explore the dashboard and local Gallery before connecting your Telegram, iCloud, or Google account?

```bash
git clone https://github.com/thebinayghimire/DayVault.git
cd DayVault
./setup.sh --demo
```

This creates an isolated Python virtual environment in `.venv`, generates 250 synthetic photos and videos under `~/.dayvault/demo/`, and opens [http://127.0.0.1:8080](http://127.0.0.1:8080) without touching any real accounts, Keychain entries, or production databases.

---

## Features

- **Multi-source append-only backup:** Sync from **Apple iCloud Photos**, **Google Photos**, or a **USB-connected iPhone or camera**. You can sync both cloud libraries together. Deleting an item from a source never deletes your backup in Telegram.
- **Read-only USB previews:** USB Plug-In sends photos as inline images and videos as playable previews. DayVault records SHA-256 hashes for the source and the delivered preview. Conversion or Telegram compression can change the delivered bytes.
- **Zero persistent Mac staging:** Streams one item at a time into `~/.dayvault/staging`, uploads it to Telegram Saved Messages, and verifies deletion of the temporary file immediately afterward.
- **Live Photo & video fidelity:** Pairs Apple Live Photo stills (`.HEIC`/`.JPG`) with their companion `.MOV` motion clips, converts `.HEIC` previews cleanly, and transcodes `.MOV` videos to streamable `.MP4` via macOS `AVFoundation`.
- **SQLite-first local Gallery:** Browse backed-up media by date, heatmap, places, tags, and search directly from `~/.dayvault/dayvault.db` and `~/.dayvault/thumbs.db`. Telegram is contacted only on demand when opening full previews or originals, backed by a bounded local LRU cache (`~/.dayvault/cache/`).
- **Verified conservative restore:** Restore any item back to `~/Downloads/DayVault Restore` (or a custom directory) using atomic `.part`-to-final linking so existing files are never overwritten, with SHA-256 verification for document backups.
- **Autonomous & power-aware scheduling:** Supports realtime, hourly, 6h/12h, daily, and continuous intervals, reactive Apple Photos `Photos.sqlite-wal` watching via BSD `kqueue`, and automatic pausing on low battery, Low Power Mode, or offline network.

---

## Prerequisites

- **Operating system:** macOS (uses macOS Keychain, `sips`, `AVFoundation`, `pmset`, `osascript`, and optional `launchd` LaunchAgent).
- **Python:** Python **3.10 or newer** (`python3 --version`, or `brew install python`).
- **Telegram API credentials:** A free personal `api_id` and `api_hash` from [my.telegram.org](https://my.telegram.org) under **API development tools**.
- **Media source (at least one):**
  - **Apple iCloud Photos:** An Apple ID with iCloud Photos enabled.
  - **Google Photos:** A Google account signed in via a local Chrome, Brave, or Playwright Chromium session (DayVault prompts to install Chromium automatically if Chrome or Brave is not installed).
  - **USB Plug-In:** A USB cable that carries data and Apple’s Swift compiler and macOS SDK. If USB setup reports that the tools are missing, run `xcode-select --install` in Terminal. Unlock your iPhone and tap **Trust** if iOS prompts you.
- **Full Disk Access (optional, for local Apple Photos watcher):** To monitor `~/Pictures/Photos Library.photoslibrary/database/Photos.sqlite-wal` for instant local sync triggers, grant Full Disk Access to your Terminal app (and Python binary if using `install-daemon`) in **System Settings > Privacy & Security > Full Disk Access**.

---

## Quickstart (guided CLI setup)

If you prefer cloning the repository manually and running the interactive setup script:

```bash
git clone https://github.com/thebinayghimire/DayVault.git
cd DayVault
./setup.sh --web     # opens the browser-based setup dashboard immediately
```

Or run `./setup.sh` without `--web` to step through the Terminal wizard (`dayvault setup`):

1. **Choose your photo source:** Apple iCloud Photos, Google Photos, or both.
2. **Connect Telegram Saved Messages:** Prompts privately for your `api_id` and `api_hash` (stored in macOS Keychain) and completes Telegram login.
3. **Connect your photo source(s):**
   - For **iCloud Photos**, authenticates in Terminal (including Apple 2FA).
   - For **Google Photos**, opens a local persistent browser window so you sign in directly with Google (DayVault never asks for or stores your Google password).
4. **Verify & launch:** Audits session file permissions (`0700`/`0600`) and offers to start the local dashboard (`http://127.0.0.1:8080`) or install the macOS LaunchAgent.

To target a specific source directly from the command line:

```bash
./setup.sh --source icloud
./setup.sh --source gphotos
./setup.sh --source both
```

---

## Manual installation & step-by-step setup

If you prefer installing and running each step manually instead of using `./setup.sh`:

```bash
git clone https://github.com/thebinayghimire/DayVault.git
cd DayVault
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

To include test dependencies (`pytest` and `pytest-asyncio`):

```bash
pip install -e ".[dev]"
```

You can then run `dayvault setup`, or configure each piece individually:

### 1. Authenticate Telegram

```bash
dayvault auth
```

This command:

- Prompts privately (hidden `getpass` input) for your Telegram **API ID** and **API Hash** from [my.telegram.org](https://my.telegram.org) and stores them in macOS Keychain under service `DayVault`.
- Prompts for your phone number, login code, and optional Telegram 2FA password.
- Saves the session to `~/.dayvault/sessions/telegram_client.session` with `0600` permissions inside a `0700` directory.
- Verifies access to your **Saved Messages** (`me`) chat with a lightweight text check (with media uploads blocked by default).

### 2. Authenticate your photo source

#### Option A: Apple iCloud Photos

```bash
dayvault icloud-auth
```

Prompts privately for your Apple ID and password (stored in macOS Keychain), handles Apple Two-Factor Authentication (2FA) in Terminal, and saves a trusted session in `~/.dayvault/sessions/icloud/` with `0700` / `0600` permissions.

> **Note**
>
> Apple passwords and 2FA codes are never entered through the web dashboard. If your iCloud session later expires, DayVault pauses syncing and asks you to re-run `dayvault icloud-auth` in Terminal.

#### Option B: Google Photos

```bash
dayvault gphotos-auth
```

Opens a local Chrome, Brave, or Playwright Chromium window (saved under `~/.dayvault/sessions/gphotos/profile` with `0700` permissions) so you can sign in to Google Photos directly. If you do not have Chrome or Brave installed, run `python -m playwright install chromium` first (or use `./setup.sh --source gphotos` / `dayvault setup`, which installs it for you).

### 3. Verify setup and permissions

```bash
dayvault status
dayvault test
```

- `dayvault status` prints masked credential status, session permissions, and local database/cache sizes.
- `dayvault test` verifies Telegram connectivity without uploading media (pass `--ping` to send a text check to Saved Messages).

### 4. Start the local dashboard and backup engine

```bash
dayvault web
```

Open the dashboard URL printed in Terminal, usually [http://127.0.0.1:8080](http://127.0.0.1:8080). Automatic backups begin when you enable **Auto-Backup** on Home or in **Settings → General**.

---

## Manage the background service

The GitHub installer registers a per-user macOS LaunchAgent. For a manual installation, use `dayvault install-daemon --open` to start the background service and open its dashboard.

```bash
dayvault daemon-status           # shows installed, loaded, and running PID state
dayvault uninstall-daemon        # unloads and removes the LaunchAgent
```

The installer uses port `8080` when available and opens the actual dashboard address if it needs a different port. Background service logs are in `~/.dayvault/logs/`.

---

## Backup, gallery, and restore behavior

### Upload modes

- **Preview mode (`preview`):** Converts HEIC/RAW images to high-quality JPEGs (via macOS `sips` + EXIF orientation handling), generates upright video thumbnails (via macOS `AVFoundation`), and uploads inline media to Saved Messages so Telegram displays them as a browsable media feed.
- **Document mode (`document`):** Uploads original files as un-recompressed Telegram documents and verifies SHA-256 hashes.
- **Live Photo pairing:** Apple Live Photo pairs (still image + companion `.mov`) are tracked together so the Gallery can play Live Photo motion clips and restore both files cleanly.

### Date-organized Gallery & caches

Browsing the Gallery is **SQLite-first**: the timeline grid, heatmap, year/month scrubber, search, tags, and places load locally from `~/.dayvault/dayvault.db` and `~/.dayvault/thumbs.db`. Telegram is only contacted on demand when you open a full preview, play a Live Photo motion clip, or download an original.

- On-demand downloads live in a bounded LRU cache at `~/.dayvault/cache/` (default 500 MB cap, configurable via `gallery_cache_mb` in Settings).
- Uploads created before Gallery indexing can be indexed anytime with:

  ```bash
  dayvault backfill-metadata [--limit 200] [--redownload] [--json]
  ```

- Clear rebuildable caches (`thumbs.db` and `cache/`) without touching your backup ledger:

  ```bash
  dayvault cache-clear
  ```

### Conservative restore

Restore any backed-up item from the dashboard (**Restore** button) or the CLI:

```bash
dayvault restore <ledger-id-or-asset-uuid>
dayvault restore <ledger-id-or-asset-uuid> --dest ~/Desktop/Recovered --json
dayvault restore-list [--page 1] [--limit 50] [--json]
```

- Downloads to a hidden `.dayvault-restore-*.part` file and finalizes atomically; existing files are never overwritten (conflicts get numbered names such as `IMG_0001 (1).jpg`).
- Default destination is `~/Downloads/DayVault Restore`.
- Document-mode backups verify SHA-256 parity against the original source hash.

---

## Configuration

DayVault does not store credentials in config files or `.env` files. Telegram and Apple credentials stay in **macOS Keychain** under the service name `DayVault`, and Google Photos uses a local `0700` browser profile. Runtime settings persist to `~/.dayvault/settings.json` (mode `0600`), and session data lives in `~/.dayvault/sessions/` (mode `0700`).

Optional environment variables (mostly useful for custom paths or testing):

| Variable | Purpose |
| --- | --- |
| `DAYVAULT_SESSION_DIR` | Override the session storage directory |
| `DAYVAULT_SETTINGS_PATH` | Override the settings file path |
| `DAYVAULT_GPHOTOS_BROWSER` | Choose Google Photos browser (`auto`, `brave`, `chrome`, or `chromium`) |

---

## Security & privacy architecture

1. **Keychain-only credentials:** `telegram_api_id`, `telegram_api_hash`, `apple_id`, and `apple_password` live exclusively in macOS Keychain under service `DayVault` and are prompted via masked `getpass` input.
2. **Restrictive file permissions:** `~/.dayvault/sessions/` is enforced to mode `0700`, session/database/settings files to mode `0600`, and processes run with `umask 0077`.
3. **Log & API sanitization:** `CredentialSanitizingFilter` redacts API IDs, API hashes, phone numbers, session tokens, and GPS coordinates/place names from `INFO+` logs and serialized error responses.
4. **Loopback-only web server:** Binds strictly to `127.0.0.1`, validates `Host`, `Origin`, and `Sec-Fetch-Site` headers to prevent DNS rebinding and CSRF, enforces a strict Content Security Policy (`default-src 'self'`), caps JSON payloads at 1 MB, and uses single-instance locking via `~/.dayvault/web.lock`.
5. **Verified destination & media guard:** Uploads go only to `'me'` (your own Telegram Saved Messages). Connection checks instantiate `DayVaultTelegramClient(..., allow_media_upload=False)` so no media can be uploaded accidentally during auth or diagnostics.

For vulnerability reporting guidelines, see [SECURITY.md](SECURITY.md).

---

## Project structure

```text
dayvault/
  auth.py             Telegram authentication & Saved Messages verification
  backfill.py         Resumable metadata and thumbnail backfill runner
  cli.py              Command-line interface (`dayvault`)
  client.py           Telethon wrapper with upload guard & secret sanitization
  coordinator.py      Sync session lock, retries, and environment guards
  daemon.py           macOS LaunchAgent plist lifecycle manager
  demo.py             Isolated synthetic dataset generator (`--demo`)
  events.py           Bounded thread-safe SSE event bus
  fetch.py            On-demand Telegram media fetcher with LRU caching
  gallery.py          SQLite-first gallery queries & keyset pagination
  icloud.py           iCloud Photos zero-storage streaming pipeline
  keychain.py         macOS Keychain credential storage
  metadata.py         EXIF/AVFoundation/osxphotos metadata extraction
  notifications.py    macOS notification helper
  photos.py           Read-only local Apple Photos inspection
  preview.py          Bounded LRU preview cache (2048px JPEG conversion)
  restore.py          SHA-256 verified conservative restore engine
  sample_media.py     Synthetic test media generators
  scheduler.py        Autonomous catch-up sync scheduler
  security.py         Log redaction, filename sanitization, loopback checks
  session_manager.py  umask 0077 and 0700/0600 permission enforcement
  settings.py         Atomic validated settings persistence
  setup_wizard.py     Interactive `dayvault setup` onboarding wizard
  sources/            Pluggable media providers (`base`, `icloud_source`, `gphotos_source`)
  static/             Local web dashboard & Gallery frontend (zero build step)
  system_monitor.py   macOS pmset power, network, disk, and staging checks
  thumbs.py           Local SQLite thumbnail store (`thumbs.db`)
  tracker.py          SQLite backup and restore ledger (`dayvault.db`)
  uploader.py         Telegram upload engine & AVFoundation video transcoding
  watcher.py          macOS `kqueue` reactive `Photos.sqlite-wal` watcher
  web_server.py       Loopback-only HTTP + SSE dashboard server
tests/                Automated pytest suite (mocked services, isolated temp DBs)
```

---

## CLI reference

| Command | Purpose |
| --- | --- |
| `dayvault` | Start the local web dashboard and open it in your browser |
| `dayvault setup [--port 8080] [--source icloud\|gphotos\|both] [--skip-icloud] [--no-browser] [--web]` | Guided first-time setup (Terminal or `--web` browser mode) |
| `dayvault auth` | Set up Telegram API credentials in Keychain and authorize Saved Messages |
| `dayvault icloud-auth [--reset]` | Authenticate Apple iCloud Photos and complete 2FA in Terminal |
| `dayvault gphotos-auth [--browser auto\|brave\|chrome\|chromium]` | Sign in to Google Photos in a local persistent browser window |
| `dayvault status` | Show masked credential status, permissions, and DB/cache sizes |
| `dayvault test [--ping]` | Test Telegram Saved Messages connectivity without uploading media |
| `dayvault audit` | Run post-authentication security audit |
| `dayvault set-credentials` | Update Telegram API credentials in macOS Keychain |
| `dayvault clear-credentials` | Remove Telegram credentials from macOS Keychain |
| `dayvault web [--port 8080] [--no-scheduler] [--daemon] [--demo] [--open]` | Start the local web dashboard and sync scheduler |
| `dayvault install-daemon [--port 8080] [--force] [--open]` | Install and load the LaunchAgent. `--open` hands off a foreground dashboard and opens the background one. |
| `dayvault daemon-status [--json]` | Inspect LaunchAgent installation and running state |
| `dayvault uninstall-daemon` | Unload and remove the `com.dayvault.web` LaunchAgent |
| `dayvault icloud-discover [--type all\|photos\|videos] [--limit 20]` | Inspect iCloud Photos items without downloading |
| `dayvault gphotos-discover [--type all\|photos\|videos] [--limit 20] [--after DATE]` | Inspect Google Photos items without downloading |
| `dayvault icloud-stream` | Stream media from iCloud to Telegram with zero persistent Mac storage |
| `dayvault restore <target> [--dest PATH] [--json]` | Restore a backed-up item from Telegram |
| `dayvault restore-list [--page 1] [--limit 50] [--json]` | View the local restore ledger |
| `dayvault backfill-metadata [--limit 200] [--redownload]` | Index metadata and thumbnails for older uploads |
| `dayvault gallery-demo [--count 5000]` | Generate isolated synthetic demo data |
| `dayvault cache-clear` | Delete rebuildable thumbnail and preview caches |

Run `dayvault <command> --help` for complete options.

---

## Troubleshooting

### Google Photos says no compatible browser was found

DayVault checks for **Brave Browser** or **Google Chrome** in `/Applications/` first, and falls back to Playwright's Chromium binary. If you use Safari or another browser, install Playwright Chromium once inside your virtual environment:

```bash
.venv/bin/python -m playwright install chromium
```

### iCloud 2FA keeps prompting or returns rate-limit errors (`-900007` or `503`)

If the background daemon is running on a short interval while your iCloud session is untrusted, repeated non-interactive checks can trigger Apple login throttling.

1. Pause or stop the background daemon first:

   ```bash
   launchctl bootout gui/$(id -u)/com.dayvault.web
   ```

2. Wait **2–3 minutes** for Apple's cooldown to clear.
3. Re-authenticate interactively in Terminal:

   ```bash
   dayvault icloud-auth
   ```

4. Restart the daemon:

   ```bash
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.dayvault.web.plist
   ```

### Photos library watcher permission errors

If logs show permission errors reading `Photos.sqlite-wal`, grant **Full Disk Access** to your Terminal app (or Python binary) in **System Settings > Privacy & Security > Full Disk Access**, then restart `dayvault web`.

### Resetting stored credentials

- Telegram credentials: `dayvault clear-credentials`
- Apple ID credentials: `dayvault icloud-auth --reset`

---

## Running tests & contributing

Run the full automated test suite locally (all network/Keychain calls are mocked):

```bash
pip install -e ".[dev]"
pytest tests/ -q
```

Contributions are welcome—see [CONTRIBUTING.md](CONTRIBUTING.md) for development guidelines and pull request expectations.

---

## License

DayVault is released under the [MIT License](LICENSE).
