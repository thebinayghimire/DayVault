# Security Policy

DayVault handles personal Apple iCloud Photos sessions, Telegram credentials, and local photo metadata. Protecting user credentials and media privacy is a core design goal of the project.

## Supported versions

Security fixes are applied to the latest commit on the `main` branch.

## Built-in security safeguards

- **Credential isolation:** Telegram `api_id`, `api_hash`, and Apple ID credentials are stored in macOS Keychain under the `DayVault` service name rather than plain-text config files.
- **Session file permissions:** Files under `~/.dayvault/sessions/` are created with `umask 0077`, mode `0700` on directories, and mode `0600` on session and SQLite files.
- **Loopback-only web dashboard:** The dashboard binds strictly to `127.0.0.1`, validates `Host` and `Origin` headers to prevent DNS rebinding, enforces a strict Content Security Policy (CSP), and caps JSON request bodies at 1 MB.
- **Log sanitization:** Loggers attach `CredentialSanitizingFilter` to mask API hashes, session tokens, phone numbers, and GPS or location details at `INFO` and above.
- **Terminal-only authentication:** Apple 2FA codes and Telegram login codes are never submitted through the web dashboard.

## Reporting a vulnerability

If you discover a security issue, credential leak, or unsafe file permission behavior, please **do not** open a public GitHub issue with exploit details or sensitive logs.

Instead:

1. Use [GitHub Private Vulnerability Reporting](https://github.com/thebinayghimire/DayVault/security/advisories/new) if enabled on the repository, or contact the maintainer privately via GitHub (`@thebinayghimire`).
2. Include a clear description of the affected file or endpoint, reproduction steps, and the potential impact.
3. Wait for confirmation before sharing details publicly.

## Before you open a pull request or issue

Never paste real logs, session files, `dayvault.db`, or terminal transcripts containing phone numbers, Apple IDs, or API hashes into issues or pull requests.
