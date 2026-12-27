#!/usr/bin/env bash
set -euo pipefail

# DayVault one-command installer for macOS.
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/thebinayghimire/DayVault/main/install.sh | bash

REPO_URL="${DAYVAULT_REPO_URL:-https://github.com/thebinayghimire/DayVault.git}"
INSTALL_DIR="${DAYVAULT_INSTALL_DIR:-$HOME/.dayvault/app}"
BIN_DIR="${DAYVAULT_BIN_DIR:-$HOME/.local/bin}"
NO_LAUNCH="${DAYVAULT_NO_LAUNCH:-0}"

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
  if command -v brew >/dev/null 2>&1; then
    echo "==> Python 3.10+ not found. Installing Python with Homebrew..."
    brew install python
    PYTHON_BIN="$(find_python || true)"
  fi
fi

if [[ -z "$PYTHON_BIN" ]]; then
  echo "Error: Python 3.10 or newer is required." >&2
  echo "Install Homebrew + Python and re-run:" >&2
  echo '  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)" && brew install python' >&2
  exit 1
fi

echo "==> Using Python: $("$PYTHON_BIN" --version) ($PYTHON_BIN)"

mkdir -p "$(dirname "$INSTALL_DIR")" "$BIN_DIR"

if [[ -d "$INSTALL_DIR/.git" ]]; then
  echo "==> Updating DayVault in $INSTALL_DIR..."
  git -C "$INSTALL_DIR" pull --ff-only --quiet || true
elif [[ -f "./pyproject.toml" && -d "./dayvault" ]]; then
  echo "==> Installing DayVault from current directory..."
  INSTALL_DIR="$(pwd)"
else
  echo "==> Downloading DayVault to $INSTALL_DIR..."
  git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi

cd "$INSTALL_DIR"

if [[ ! -d ".venv" ]]; then
  echo "==> Creating isolated environment..."
  "$PYTHON_BIN" -m venv .venv
fi

echo "==> Installing DayVault dependencies..."
.venv/bin/python -m pip install --upgrade pip --quiet
.venv/bin/pip install -e . --quiet

ln -sf "$INSTALL_DIR/.venv/bin/dayvault" "$BIN_DIR/dayvault"

if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
  echo "==> Note: Add $BIN_DIR to your PATH to run 'dayvault' from anywhere:"
  echo "    export PATH=\"$BIN_DIR:\$PATH\""
fi

if [[ "$NO_LAUNCH" == "1" ]]; then
  echo "==> Installation complete. Start anytime with: $BIN_DIR/dayvault"
  exit 0
fi

echo "==> Starting DayVault dashboard at http://127.0.0.1:8080..."
exec "$INSTALL_DIR/.venv/bin/dayvault" web --open
