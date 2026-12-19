# DayVault

**Personal macOS backup utility that streams iCloud Photos to Telegram Saved Messages — with a local web dashboard, an autonomous scheduler, and verified restore.**

![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![Platform: macOS](https://img.shields.io/badge/platform-macOS-lightgrey)
![Version 0.3.0](https://img.shields.io/badge/version-0.3.0-green)

DayVault backs up your own iCloud photo library to your own Telegram
Saved Messages. Assets are streamed one at a time, uploaded, and the
transient local copy is deleted and verified — so the Mac keeps
**0 MB of persistent backup storage**. Everything runs locally: the
dashboard binds to `127.0.0.1` only, credentials live in macOS Keychain,
and nothing is exposed to the network.

> **Personal project.** DayVault is built for backing up your own media
> to your own account. Use it in line with Apple's and Telegram's terms,
> and keep in mind Telegram is a messaging service, not a dedicated
> backup provider — treat it as one copy, not your only copy.

## Features

- **Direct iCloud → Telegram pipeline** — streams each asset from iCloud
  Photos, uploads it to Saved Messages, then deletes and verifies
  deletion of the transient file.
- **Original quality or preview** — `document` mode preserves the exact
  file (SHA-256 verified); `preview` mode uploads an inline-viewable
  photo/video.
- **Local web dashboard** — live sync status and per-item progress over
  Server-Sent Events, backup history with search and filtering, and
  one-click restore.
- **Autonomous scheduler** — realtime, hourly, every 6/12 hours, daily
  at 02:00 or 08:00, or continuous, with catch-up after sleep/restart.
  Automatic sync is **off** until you enable it.
- **Verified restore** — download any successful backup back from
  Telegram, with hash checking for `document`-mode items and
  never-overwrite file handling.
- **Power-aware guards** — pauses on low battery, Low Power Mode, or
  offline network; optional resume on AC power.
- **Apple Photos support** — read-only discovery and bit-exact export
  from a local Photos library via `osxphotos`.
- **Native macOS notifications** on completion or failure, plus an
  optional LaunchAgent to start the dashboard at login.

## Requirements

- macOS (Keychain, Photos, and LaunchAgent integration are macOS-only)
- Python 3.10 or newer
- A Telegram account and your own Telegram API ID / API Hash
  (from [my.telegram.org](https://my.telegram.org))
- An Apple ID with iCloud Photos, for the iCloud pipeline

## Installation

```bash
git clone https://github.com/thebinayghimire/DayVault.git
cd DayVault
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Quickstart

```bash
# 1. Inspect security and configuration status (values are masked)
dayvault status

# 2. Authenticate your Telegram account
#    Prompts privately for API ID / API Hash, stores them in macOS
#    Keychain, then handles phone number, login code, and optional 2FA.
dayvault auth

# 3. Authenticate iCloud Photos (2FA is handled in the terminal only)
dayvault icloud-auth

# 4. Preview what would be backed up, without uploading anything
dayvault icloud-stream --dry-run

# 5. Start the dashboard and scheduler
dayvault web
open http://127.0.0.1:8080
```

Test the Telegram connection at any time:

```bash
dayvault test          # verify Saved Messages access, no media uploaded
dayvault test --ping   # also send a small text ping to Saved Messages
```

## Usage

### Dashboard and scheduler

```bash
dayvault web [--port 8080] [--no-scheduler] [--daemon]
```

The dashboard provides live status, history, restore, and schedule
controls. Safety defaults: automatic synchronization stays off until
enabled in the Schedule card, `dry_run` discovers assets without
uploading, and battery / Low Power Mode pausing is on by default. If
Apple requires reauthentication, the dashboard asks you to run
`dayvault icloud-auth` in the terminal — Apple credentials are never
entered into the web app.

### Restore

```bash
dayvault restore <ledger-id-or-asset-uuid>
dayvault restore <id> --dest ~/Desktop/Recovered --json
dayvault restore-list [--page 1] [--limit 50] [--json]
```

Restores are conservative by design: one at a time, downloaded to a
hidden `.dayvault-restore-*.part` file and finalized atomically, so an
existing file is **never overwritten** (conflicts get a numbered name
such as `IMG_0001 (1).jpg`). `document`-mode backups are checked
against the original SHA-256; `preview` backups may be recompressed by
Telegram, so a hash difference is reported without discarding the file.
The default destination is `~/Downloads/DayVault Restore`, and restores
never delete or modify the Telegram message.

### Start automatically at login (optional)

Installing the LaunchAgent is always an explicit action:

```bash
dayvault install-daemon     # installs and loads com.dayvault.web
dayvault daemon-status      # installed / loaded / running state
dayvault uninstall-daemon   # unload and remove it
```

The agent runs `python -m dayvault web --daemon --port 8080`, writes
logs to `~/.dayvault/logs/`, and contains no credentials.

### CLI reference

```bash
dayvault status | auth | test [--ping] | audit
dayvault set-credentials | clear-credentials
dayvault icloud-auth | icloud-discover | icloud-stream [--dry-run]
dayvault photos-discover | photos-export-test
dayvault web | install-daemon | uninstall-daemon | daemon-status
dayvault restore <id> | restore-list
```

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

```bash
pip install pytest pytest-asyncio
pytest tests/
```

## Contributing

Issues and pull requests are welcome. Please keep changes focused, add
or update tests for behavior changes, and never commit credentials,
session files, or personal media — the `.gitignore` covers the common
cases, but check `git status` before pushing.

## License

No license has been chosen for this project yet. Until one is added,
all rights are reserved by the author; please open an issue if you
would like to reuse the code.
