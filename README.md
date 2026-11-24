# DayVault - Secure Telegram Credential & Storage Manager

DayVault is a secure backup and storage engine using Telegram's cloud storage infrastructure. It is designed from the ground up for maximum privacy, strict permission enforcement, and credential isolation.

---

## Security Architecture

1. **macOS Keychain Storage**
   - API ID (`telegram_api_id`) and API Hash (`telegram_api_hash`) are stored exclusively in macOS Keychain under service name `DayVault`.
   - Credentials are never hardcoded into source code or saved to unencrypted configuration files.
2. **Private Interactive Prompting**
   - If credentials are not present in Keychain, DayVault privately prompts the user using masked password fields (`getpass`).
   - Keystrokes are not echoed in the terminal.
3. **Log & Terminal Output Sanitization**
   - All loggers attach a `CredentialSanitizingFilter` that redacts API IDs, API hashes, and phone numbers.
   - Diagnostic status commands display masked values (e.g. `****5678`).
4. **Restrictive Session Permissions**
   - Session storage directory (`~/.dayvault/sessions`) is enforced to mode `0700` (`drwx------`).
   - Telethon session database (`telegram_client.session`) and SQLite journals are enforced to mode `0600` (`-rw-------`).
   - The process runs with `umask 0077` to prevent permissive file creation.
5. **Saved Messages Destination Verification**
   - Authenticates destination `'me'` (Telegram's Saved Messages dialog for the logged-in user).
6. **Media Protection Guard**
   - A strict software safety guard (`allow_media_upload=False`) blocks any file or media upload during connection verification. No photos or videos can be sent without explicit user confirmation.

---

## Quickstart

### 1. Installation
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

### 2. Inspect Security & Configuration Status
```bash
dayvault status
```

### 3. Authenticate Personal Telegram Account
Run the interactive setup command:
```bash
dayvault auth
```
This command will:
- Privately prompt for your **API ID** and **API Hash** (if not already in macOS Keychain).
- Securely save them to macOS Keychain.
- Connect to Telegram and prompt for your phone number, Telegram login code, and optional 2FA password.
- Enforce strict `0700` / `0600` permissions on the session file.
- Authenticate the Saved Messages destination.
- Send a lightweight verification text ping to your Saved Messages chat (without uploading any media).

### 4. Test Connection Anytime
```bash
dayvault test
```
To also deliver a text verification ping to Saved Messages:
```bash
dayvault test --ping
```

### 5. Manage Credentials
Update credentials privately:
```bash
dayvault set-credentials
```

Clear stored credentials from Keychain:
```bash
dayvault clear-credentials
```

---

## Local Dashboard & Autonomous Backups

DayVault 0.2 added a fully local backup service. Nothing is exposed to the
network: the dashboard binds to `127.0.0.1` only and talks to the same upload
engine used by the CLI. DayVault 0.3 completes the lifecycle with verified
restore from Telegram.

```bash
# Start the dashboard + scheduler (foreground)
dayvault web

# Then open:
open http://127.0.0.1:8080
```

The dashboard provides:

- Live sync status, per-item progress, and session totals over Server-Sent Events (SSE).
- Automatic reconnection with a polling fallback if the stream drops.
- Backup history with filtering, search, pagination, and per-item details.
- Restore any successful backup from Telegram with one click, plus a Recent
  restores card and restore ledger.
- Schedule controls: hourly, every 6/12 hours, daily at 02:00 or 08:00, or continuous polling.
- Power policy: pause on low battery, Low Power Mode, or offline network; optional resume on AC.
- Native macOS notifications on completion or failure.
- Inventory refresh, retry-failed, pause/resume/cancel, and transient-file cleanup.
- Optional post-upload delivery verification (downloads the delivered media back temporarily, hashes it, and deletes it).

### Safety defaults

- Automatic synchronization is **off** until you enable it in the Schedule card.
- `dry_run` discovers assets without uploading anything.
- Battery and Low Power Mode pausing are enabled by default.
- iCloud reauthentication is terminal-only: if Apple requires 2FA, the
  dashboard shows **Reauthentication required** and asks you to run
  `dayvault icloud-auth`. Apple credentials are never entered into the web app.

### Zero persistent Mac storage

Every iCloud asset is streamed one at a time into a `transient_*` file inside
`~/.dayvault/staging`, uploaded to Telegram, and deleted in a `finally` block.
Deletion is verified and the result is stored in SQLite (`cleanup_verified`,
`cleanup_timestamp`). Stale `transient_*` and `verification/verify_*` files are
removed on startup; legacy exports and other user files are never touched.

### Restore & export

Every successful backup can be downloaded back from Telegram Saved Messages,
from the dashboard (`Restore` on a backup row) or from the CLI:

```bash
dayvault restore <ledger-id-or-asset-uuid>
dayvault restore <id> --dest ~/Desktop/Recovered --json
dayvault restore-list [--page 1] [--limit 50] [--json]
```

Restores are deliberately conservative:

- One restore runs at a time; the dashboard shows progress and the result.
- Files download to a hidden `.dayvault-restore-*.part` file and are finalized
  with an atomic hard link, so an existing file is **never overwritten**.
- Conflicts get a numbered name (`IMG_0001 (1).jpg`). The restore folder and
  restored files are created with `0700` / `0600` permissions.
- `document`-mode backups are checked against the original SHA-256. `preview`
  backups may be recompressed by Telegram, so a hash difference is reported but
  does not discard the restored file.
- Every attempt is written to the local `restores` ledger (`pending`,
  `completed`, or `failed`) and reflected in the dashboard's Recent restores
  card. Restores never delete or modify the Telegram message.
- The default destination is `~/Downloads/DayVault Restore`; the web
  dashboard always uses that folder.

### Start automatically at login (optional)

Installing the LaunchAgent is an explicit action. DayVault never installs it
without being asked:

```bash
dayvault install-daemon          # installs and loads com.dayvault.web
dayvault daemon-status           # shows installed/loaded/running state
dayvault uninstall-daemon        # unloads and removes it
```

The agent runs `python -m dayvault web --daemon --port 8080`, writes logs to
`~/.dayvault/logs/`, and contains no credentials.

### Dashboard security posture

- Loopback-only bind, with Host and Origin validation to block DNS rebinding.
- Strict Content-Security-Policy and related headers; no CDN, inline script, or build step.
- JSON bodies capped at 1 MB and required to be `application/json`.
- Single-instance `flock` at `~/.dayvault/web.lock`.
- Only sanitized, non-secret values are returned by the API or written to logs.
- Settings persist atomically to `~/.dayvault/settings.json` (mode `0600`).
- Database queries are parameterized, and upload search escapes SQL `LIKE` wildcards.

### CLI reference (new commands)

```bash
dayvault web [--port 8080] [--no-scheduler] [--daemon]
dayvault install-daemon [--port 8080] [--force]
dayvault uninstall-daemon
dayvault daemon-status [--json]
dayvault restore <ledger-id-or-asset-uuid> [--dest PATH] [--json]
dayvault restore-list [--page 1] [--limit 50] [--json]
```

---

## Date-Organized Gallery

The dashboard includes a **Gallery** view that organizes every uploaded asset by
capture date — timeline grid, heatmap, year/month scrubber, search, places, and
a full-screen lightbox with EXIF details.

Browsing is **SQLite-first**: the timeline, metadata, tags, places, and
thumbnails all come from local databases and never touch the network. Telegram
is contacted only on demand — when you open a preview, play a Live Photo motion
clip, or download an original whose bytes aren't on disk yet. Downloads land in
a bounded, mode-`0700` LRU cache (`~/.dayvault/cache/`, default 500 MB, cap
configurable via `gallery_cache_mb` in Settings) and are served back with byte
Range support, so repeated views never re-download.

### Index older uploads

Uploads that predate the gallery can be indexed in bulk (metadata + thumbnails),
resumable and idempotent — run it again to finish any remaining work:

```bash
dayvault backfill-metadata [--limit 200] [--redownload] [--json]
```

It refuses to run while a sync is active, pauses on low battery or offline
network, and can be stopped between assets. `--redownload` re-extracts rows
whose extraction is outdated.

### Rebuildable caches

The only persistent media stores are `~/.dayvault/thumbs.db` (~300 px
thumbnails) and `~/.dayvault/cache/` (previews + on-demand downloads). Both are
disposable and rebuildable. `dayvault status` reports their size, and this
wipes them:

```bash
dayvault cache-clear
```

### Try it without touching your real data

```bash
dayvault gallery-demo [--count 5000]   # build synthetic demo assets
dayvault web --demo                    # serve the demo dashboard
```

Demo mode is fully isolated under `~/.dayvault/demo/` (own database, media,
settings, and cache), is read-only — no Telegram fetch or restore — and never
touches your real ledger or credentials.

### Privacy posture

- Gallery pages and the lightbox never send your photos anywhere: `img-src
  'self' data: blob:` / `media-src 'self' blob:` under the existing strict CSP.
- Logs are scrubbed of GPS coordinates, addresses, and place names at INFO+.
- Restore (the only write path) reuses the existing verified `RestoreService`;
  every other gallery action is read-only.

---

## Running Automated Tests
```bash
pytest tests/
```
