#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "Error: DayVault requires macOS (uses Keychain, sips, AVFoundation, and launchd)." >&2
  exit 1
fi

find_python() {
  local candidates=(
    "${PYTHON:-}"
    "python3"
    "/opt/homebrew/bin/python3"
    "/usr/local/bin/python3"
    "python3.13"
    "python3.12"
    "python3.11"
    "python3.10"
  )
  for bin in "${candidates[@]}"; do
    [[ -z "$bin" ]] && continue
    if command -v "$bin" >/dev/null 2>&1; then
      if "$bin" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
        command -v "$bin"
        return 0
      fi
    fi
  done
  return 1
}

PYTHON_BIN="$(find_python || true)"
if [[ -z "$PYTHON_BIN" ]]; then
  echo "Error: Python 3.10 or newer is required." >&2
  echo "Install it with Homebrew and re-run:" >&2
  echo "  brew install python" >&2
  exit 1
fi

echo "==> Using Python: $("$PYTHON_BIN" --version) ($PYTHON_BIN)"

if [[ ! -d ".venv" ]]; then
  echo "==> Creating virtual environment in .venv..."
  "$PYTHON_BIN" -m venv .venv
fi

echo "==> Installing DayVault and dependencies..."
.venv/bin/python -m pip install --upgrade pip --quiet
.venv/bin/pip install -e . --quiet

if [[ "${1:-}" == "--demo" ]]; then
  echo "==> Generating isolated demo library (250 synthetic items)..."
  .venv/bin/dayvault gallery-demo --count 250
  echo "==> Opening http://127.0.0.1:8080 (Ctrl+C to stop)..."
  (sleep 1 && open "http://127.0.0.1:8080" >/dev/null 2>&1 || true) &
  exec .venv/bin/dayvault web --demo
fi

if [[ "${1:-}" == "--web" ]]; then
  echo "==> Opening DayVault browser setup at http://127.0.0.1:8080 (Ctrl+C to stop)..."
  exec .venv/bin/dayvault web --open
fi

# Ensure a browser binary is available if Google Photos was requested explicitly
for arg in "$@"; do
  if [[ "$arg" == "gphotos" || "$arg" == "both" ]]; then
    if [[ ! -d "/Applications/Google Chrome.app" && ! -d "/Applications/Brave Browser.app" ]]; then
      echo "==> Installing Playwright Chromium for Google Photos sign-in..."
      .venv/bin/python -m playwright install chromium
    fi
    break
  fi
done

exec .venv/bin/dayvault setup "$@"
