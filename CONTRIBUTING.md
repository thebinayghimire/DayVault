# Contributing to DayVault

Contributions, bug reports, and documentation improvements are welcome. DayVault is designed to run locally on macOS with zero third-party cloud telemetry and strict privacy guarantees.

## Local development setup

1. Fork and clone the repository:

   ```bash
   git clone https://github.com/thebinayghimire/DayVault.git
   cd DayVault
   ```

2. Create a Python virtual environment and install DayVault in editable mode with test dependencies:

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -e ".[dev]"
   ```

3. Run the automated test suite:

   ```bash
   pytest tests/
   ```

## Testing without personal accounts

You do not need to connect a real Apple ID or Telegram account to develop or test UI and gallery changes:

- Run `pytest tests/` to execute the full unit and integration suite using mocked services and temporary SQLite databases.
- Use isolated demo mode to populate synthetic assets under `~/.dayvault/demo/` and preview the web dashboard:

  ```bash
  dayvault gallery-demo --count 250
  dayvault web --demo
  ```

Demo mode is read-only and never touches your real `~/.dayvault/dayvault.db`, Keychain entries, or sessions.

## Code and security guidelines

When submitting changes, keep these project invariants intact:

- **Never log secrets or PII:** Keep `CredentialSanitizingFilter` and `redact_secrets` / `sanitize_error` in place for all new log lines, API responses, and error messages.
- **Preserve loopback isolation:** Do not bind the web server to `0.0.0.0`, add external CDN dependencies, or weaken `Host`, `Origin`, or Content Security Policy headers.
- **Never write credentials to disk:** Store secrets only in macOS Keychain via `dayvault/keychain.py`, and keep `~/.dayvault/` file permissions restricted (`0700` directories, `0600` files).
- **Avoid hardcoded user paths:** Always use `Path.home()`, `tempfile`, or pytest's `tmp_path` fixture rather than machine-specific paths.
- **Add tests for behavior changes:** Ensure `pytest tests/` passes completely before opening a pull request.

## Pull request workflow

1. Create a focused branch from `main` (for example, `fix/gallery-filter` or `docs/setup-steps`).
2. Make small, well-scoped commits with clear descriptions.
3. Run `pytest tests/` and verify `git status` contains no `.db`, `.log`, `.session`, or `.env` files.
4. Open a pull request describing what changed, why it matters, and how you tested it.
