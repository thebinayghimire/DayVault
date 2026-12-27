# DayVault

A local-first macOS backup utility and photo gallery that mirrors your Apple iCloud Photos library to your private Telegram **Saved Messages** (`me`), with zero persistent Mac media staging, SHA-256 integrity tracking, and verified restore.

Every credential stays in your macOS Keychain, every database and session file stays on your Mac under `~/.dayvault/`, and the built-in web dashboard binds strictly to `127.0.0.1`.

![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![Platform: macOS](https://img.shields.io/badge/platform-macOS-lightgrey)
![Version 0.3.0](https://img.shields.io/badge/version-0.3.0-green)

## Why DayVault

- **Zero persistent staging:** Streams one iCloud asset at a time into `~/.dayvault/staging`, uploads it to Telegram Saved Messages, and verifies deletion of the temporary file immediately afterward.
- **No external servers or telemetry:** Runs 100% locally on your Mac. The web dashboard is served over `127.0.0.1:8080` with no CDN scripts or external trackers.
- **Date-organized local Gallery:** Browse backed-up photos and videos by date, search metadata and places, play Live Photos, and stream previews on demand from a bounded local LRU cache (`~/.dayvault/cache/`).
- **Verified conservative restore:** Download any backed-up item back to `~/Downloads/DayVault Restore` (or a custom directory) using atomic temp-to-final linking so existing files are never overwritten.
- **Autonomous & power-aware scheduling:** Supports realtime, hourly, 6h/12h, daily, and continuous intervals, reactive Apple Photos `Photos.sqlite-wal` watching, and automatic pausing on low battery, Low Power Mode, or offline network.

## Features

## Prerequisites

- **Operating system:** macOS (uses macOS Keychain, `sips`, `AVFoundation`, `pmset`, `osascript`, and optional `launchd` LaunchAgent).
- **Python:** Python **3.10 or newer** (`python3 --version`).
- **Telegram API credentials:** A free personal `api_id` and `api_hash` from [my.telegram.org](https://my.telegram.org) under **API development tools**.
- **Apple account:** An Apple ID with **iCloud Photos** enabled.
- **Full Disk Access (optional, for local Photos watcher):** If you want DayVault's reactive watcher to monitor `~/Pictures/Photos Library.photoslibrary/database/Photos.sqlite-wal`, grant Full Disk Access to your Terminal app (and Python binary if using `install-daemon`) in **System Settings > Privacy & Security > Full Disk Access**.

---

## Quickstart (automated setup)

Clone the repository and run the setup script:

```bash
git clone https://github.com/thebinayghimire/DayVault.git
cd DayVault
./setup.sh
```

`./setup.sh` automatically checks for Python 3.10+ on macOS, creates `.venv`, installs DayVault, and launches the guided `dayvault setup` wizard to:

1. Check existing credentials and prompt for Telegram API keys (`https://my.telegram.org`) and login if needed.
2. Connect Apple iCloud Photos (including terminal 2FA).
3. Verify session permissions and offer to launch the local dashboard (`http://127.0.0.1:8080`) or install the background LaunchAgent.

### Try demo mode in one command (no accounts needed)

If you want to explore the dashboard and Gallery UI before connecting your real Telegram or iCloud account:

```bash
./setup.sh --demo
```

This creates `.venv` if needed, generates 250 synthetic assets under `~/.dayvault/demo/`, opens [http://127.0.0.1:8080](http://127.0.0.1:8080), and never touches your real ledger, credentials, or Telegram account.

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

You can then run the guided wizard directly with `dayvault setup`, or run each step individually:

### 1. Authenticate Telegram

Run the interactive Telegram setup command:

```bash
dayvault auth
```

This command will:

- Prompt privately (using hidden `getpass` input) for your Telegram **API ID** and **API Hash** from [my.telegram.org](https://my.telegram.org) and store them in macOS Keychain under service `DayVault`.
- Connect to Telegram and prompt for your phone number, login code, and optional Telegram 2FA password.
- Save the session to `~/.dayvault/sessions/telegram_client.session` with `0600` permissions inside a `0700` directory.
- Verify access to your **Saved Messages** (`me`) chat with a lightweight text ping (with media uploads blocked by default).

### 2. Authenticate Apple iCloud Photos

Run the terminal-only iCloud setup command:

```bash
dayvault icloud-auth
```

This command prompts privately for your Apple ID and password (stored in macOS Keychain), handles Apple Two-Factor Authentication (2FA) in the terminal, and saves a trusted session in `~/.dayvault/sessions/icloud/` with `0700` / `0600` permissions.

> **Note**
>
> Apple passwords and 2FA codes are never entered through the web dashboard. If your iCloud session later expires, DayVault pauses syncing and asks you to re-run `dayvault icloud-auth` in Terminal.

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

Open [http://127.0.0.1:8080](http://127.0.0.1:8080) in your browser. Automatic synchronization starts **off** by default until you enable it in the dashboard's **Schedule** settings.

---

## Optional: Run automatically in the background (`launchd`)

Once you have verified `dayvault web` works in the foreground, you can install a macOS LaunchAgent so DayVault starts automatically at login:

```bash
dayvault install-daemon          # writes and loads ~/Library/LaunchAgents/com.dayvault.web.plist
dayvault daemon-status           # shows installed, loaded, and running PID state
dayvault uninstall-daemon        # unloads and removes the LaunchAgent
```

The LaunchAgent runs `python -m dayvault web --daemon --port 8080`, writes logs to `~/.dayvault/logs/`, and contains no secrets or credentials.

---

## Backup, gallery, and restore behavior

### Upload modes

- **Preview mode (`preview`):** Converts HEIC/RAW images to high-quality JPEGs (via macOS `sips` + EXIF orientation handling), generates upright video thumbnails (via macOS `AVFoundation`), and uploads inline media to Saved Messages so Telegram displays them as a browsable media feed.
- **Document mode (`document`):** Uploads original files as un-recompressed Telegram documents and verifies SHA-256 hashes.
- **Live Photo pairing:** Apple Live Photo pairs (still image + companion `.mov`) are tracked together so the Gallery can play Live Photo motion clips.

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

Run `dayvault <command> --help` for full options.

## Configuration

DayVault does not use a config file with secrets. Telegram and Apple
credentials are stored in **macOS Keychain** under the service name
`DayVault` and entered through masked terminal prompts. Runtime
settings persist to `~/.dayvault/settings.json` (mode `0600`), and
session data lives in `~/.dayvault/sessions` (mode `0700`).

Two optional environment variables override local paths, mainly for
testing:

| Variable | Purpose |
| --- | --- |
| `DAYVAULT_SESSION_DIR` | Override the session storage directory |
| `DAYVAULT_SETTINGS_PATH` | Override the settings file path |

## Security model

- **Keychain-only credentials** — API ID, API hash, and Apple password
  are never hardcoded or written to unencrypted config files.
- **Masked prompting** — credentials are entered with `getpass`;
  keystrokes are not echoed.
- **Log sanitization** — a `CredentialSanitizingFilter` redacts API IDs,
  API hashes, and phone numbers from logs and terminal output; status
  commands show masked values (e.g. `****5678`).
- **Restrictive permissions** — session directory `0700`, session and
  settings files `0600`, process `umask 0077`.
- **Verified destination** — uploads go only to `'me'`, your own
  Telegram Saved Messages.
- **Media guard** — connection verification cannot upload media
  (`allow_media_upload=False`); uploads require explicit confirmation
  or an enabled schedule.
- **Loopback-only dashboard** — binds to `127.0.0.1` with Host/Origin
  validation, a strict Content-Security-Policy, no CDN or inline
  scripts, 1 MB JSON body cap, and parameterized database queries.

If you find a security issue, please open a GitHub issue without
including any credentials or personal data.

## Project structure

```text
dayvault/
  cli.py            Command-line interface
  icloud.py         iCloud Photos streaming pipeline
  uploader.py       Telegram upload engine
  coordinator.py    Sync session, retries, and guards
  scheduler.py      Autonomous scheduling
  web_server.py     Local dashboard server (loopback only)
  restore.py        Verified restore from Telegram
  keychain.py       macOS Keychain credential storage
  security.py       Sanitization and permission hardening
  static/           Dashboard frontend (no build step)
tests/              Pytest suite
```

## Running tests

## Security & privacy architecture

1. **macOS Keychain storage:** `telegram_api_id`, `telegram_api_hash`, `apple_id`, and `apple_password` live exclusively in macOS Keychain under service `DayVault`.
2. **Restrictive permissions:** `~/.dayvault/sessions/` is enforced to mode `0700`, session/database files to `0600`, and processes run with `umask 0077`.
3. **Log & API sanitization:** `CredentialSanitizingFilter` redacts API IDs, API hashes, phone numbers, session tokens, and GPS coordinates/place names at `INFO+`.
4. **Loopback-only web server:** Binds strictly to `127.0.0.1`, validates `Host` and `Origin` headers to prevent DNS rebinding, enforces a strict Content Security Policy (`default-src 'self'`), caps JSON payloads at 1 MB, and enforces single-instance locking via `~/.dayvault/web.lock`.
5. **Media upload guard:** Connection checks instantiate `DayVaultTelegramClient(..., allow_media_upload=False)` so no media can be uploaded accidentally during auth or diagnostics.

For security reporting guidelines, see [SECURITY.md](SECURITY.md).

---

## CLI reference

| Command | Purpose |
| --- | --- |
| `dayvault setup [--port 8080] [--skip-icloud] [--no-browser]` | Guided first-time setup wizard (Telegram, iCloud, dashboard/daemon) |
| `dayvault auth` | Set up Telegram API credentials in Keychain and authorize Saved Messages |
| `dayvault icloud-auth [--reset]` | Authenticate Apple iCloud Photos and complete 2FA in Terminal |
| `dayvault status` | Show masked credential status, permissions, and DB/cache sizes |
| `dayvault test [--ping]` | Test Telegram Saved Messages connectivity without uploading media |
| `dayvault audit` | Run post-authentication security audit |
| `dayvault set-credentials` | Update Telegram API credentials in macOS Keychain |
| `dayvault clear-credentials` | Remove Telegram credentials from macOS Keychain |
| `dayvault web [--port 8080] [--no-scheduler] [--daemon] [--demo]` | Start the local web dashboard and sync scheduler |
| `dayvault install-daemon [--port 8080] [--force]` | Install and load the `com.dayvault.web` LaunchAgent |
| `dayvault daemon-status [--json]` | Inspect LaunchAgent installation and running state |
| `dayvault uninstall-daemon` | Unload and remove the `com.dayvault.web` LaunchAgent |
| `dayvault icloud-discover` | Inspect iCloud Photos items without downloading |
| `dayvault icloud-stream` | Stream media from iCloud to Telegram with zero persistent Mac storage |
| `dayvault restore <target> [--dest PATH] [--json]` | Restore a backed-up item from Telegram |
| `dayvault restore-list [--page 1] [--limit 50] [--json]` | View the local restore ledger |
| `dayvault backfill-metadata [--limit 200] [--redownload]` | Index metadata and thumbnails for older uploads |
| `dayvault gallery-demo [--count 5000]` | Generate isolated synthetic demo data |
| `dayvault cache-clear` | Delete rebuildable thumbnail and preview caches |

---

## Troubleshooting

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

Run the test suite locally:

```bash
pytest tests/ -q
```

Contributions are welcome—see [CONTRIBUTING.md](CONTRIBUTING.md) for development guidelines and pull request expectations.

---

## License

DayVault is released under the [MIT License](LICENSE).
