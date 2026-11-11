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

## Running Automated Tests
```bash
pytest tests/
```
