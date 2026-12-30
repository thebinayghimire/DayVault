#!/usr/bin/env bash
set -euo pipefail

# DayVault one-command installer for macOS.
# Works even on a clean Mac without git, Homebrew, or Python 3.10+.
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/thebinayghimire/DayVault/main/install.sh | bash

REPO_SLUG="${DAYVAULT_REPO_SLUG:-thebinayghimire/DayVault}"
REPO_URL="${DAYVAULT_REPO_URL:-https://github.com/$REPO_SLUG.git}"
REPO_REF="${DAYVAULT_REPO_REF:-}"
TARBALL_URL="${DAYVAULT_TARBALL_URL:-https://github.com/$REPO_SLUG/archive/refs/heads/${REPO_REF:-main}.tar.gz}"
INSTALL_DIR="${DAYVAULT_INSTALL_DIR:-$HOME/.dayvault/app}"
BIN_DIR="${DAYVAULT_BIN_DIR:-$HOME/.local/bin}"
NO_LAUNCH="${DAYVAULT_NO_LAUNCH:-0}"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "Error: DayVault requires macOS (uses Keychain, sips, AVFoundation, and launchd)." >&2
  exit 1
fi

export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"

has_xcode_clt() {
  xcode-select -p >/dev/null 2>&1
}

is_real_python_310_plus() {
  local bin="$1"
  [[ -z "$bin" ]] && return 1
  # Avoid triggering macOS /usr/bin/python3 stub when Xcode CLT is not installed.
  if [[ "$bin" == "/usr/bin/python3" ]] && ! has_xcode_clt; then
    return 1
  fi
  "$bin" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1
}

find_python() {
  local candidates=(
    "${PYTHON:-}"
    "/opt/homebrew/bin/python3"
    "/usr/local/bin/python3"
    "python3.13"
    "python3.12"
    "python3.11"
    "python3.10"
    "python3"
  )
  for candidate in "${candidates[@]}"; do
    [[ -z "$candidate" ]] && continue
    local resolved
    resolved="$(command -v "$candidate" 2>/dev/null || true)"
    [[ -z "$resolved" ]] && continue
    if is_real_python_310_plus "$resolved"; then
      echo "$resolved"
      return 0
    fi
  done
  return 1
}

find_uv() {
  for candidate in "uv" "$HOME/.local/bin/uv" "/opt/homebrew/bin/uv" "/usr/local/bin/uv"; do
    if command -v "$candidate" >/dev/null 2>&1; then
      command -v "$candidate"
      return 0
    fi
  done
  return 1
}

mkdir -p "$(dirname "$INSTALL_DIR")" "$BIN_DIR"

# 1. Obtain DayVault source without requiring git / Xcode Command Line Tools.
if [[ -z "$REPO_REF" && -f "./pyproject.toml" && -d "./dayvault" ]]; then
  echo "==> Installing DayVault from current directory..."
  INSTALL_DIR="$(pwd)"
elif [[ -d "$INSTALL_DIR/.git" ]] && has_xcode_clt && command -v git >/dev/null 2>&1; then
  echo "==> Updating DayVault in $INSTALL_DIR..."
  if [[ -n "$REPO_REF" ]]; then
    remote_ref="refs/remotes/origin/$REPO_REF"
    if ! git -C "$INSTALL_DIR" config --get-all remote.origin.fetch | grep -Fxq \
      -e '+refs/heads/*:refs/remotes/origin/*' -e 'refs/heads/*:refs/remotes/origin/*' \
      -e "+refs/heads/$REPO_REF:$remote_ref" -e "refs/heads/$REPO_REF:$remote_ref"; then
      git -C "$INSTALL_DIR" remote set-branches --add origin "$REPO_REF"
    fi
    git -C "$INSTALL_DIR" fetch --quiet origin "refs/heads/$REPO_REF:$remote_ref"
    if [[ "$(git -C "$INSTALL_DIR" branch --show-current)" != "$REPO_REF" ]]; then
      if git -C "$INSTALL_DIR" show-ref --verify --quiet "refs/heads/$REPO_REF"; then
        git -C "$INSTALL_DIR" checkout --quiet "$REPO_REF"
      else
        git -C "$INSTALL_DIR" checkout --quiet -b "$REPO_REF" "$remote_ref"
      fi
    fi
    git -C "$INSTALL_DIR" merge --ff-only --quiet "$remote_ref"
    git -C "$INSTALL_DIR" branch --quiet --set-upstream-to="origin/$REPO_REF" "$REPO_REF"
  else
    git -C "$INSTALL_DIR" pull --ff-only --quiet
  fi
elif has_xcode_clt && command -v git >/dev/null 2>&1 && [[ ! -d "$INSTALL_DIR" ]]; then
  echo "==> Downloading DayVault to $INSTALL_DIR..."
  if [[ -n "$REPO_REF" ]]; then
    git clone --depth 1 --branch "$REPO_REF" "$REPO_URL" "$INSTALL_DIR"
  else
    git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
  fi
else
  echo "==> Downloading DayVault archive to $INSTALL_DIR..."
  TMP_DIR="$(mktemp -d)"
  trap 'rm -rf "$TMP_DIR"' EXIT
  curl -fsSL "$TARBALL_URL" -o "$TMP_DIR/dayvault.tar.gz"
  tar -xzf "$TMP_DIR/dayvault.tar.gz" -C "$TMP_DIR"
  EXTRACTED_DIR="$(find "$TMP_DIR" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  if [[ -z "$EXTRACTED_DIR" || ! -f "$EXTRACTED_DIR/pyproject.toml" ]]; then
    echo "Error: Downloaded archive did not contain DayVault source files." >&2
    exit 1
  fi
  rm -rf "$INSTALL_DIR"
  mv "$EXTRACTED_DIR" "$INSTALL_DIR"
  rm -rf "$TMP_DIR"
  trap - EXIT
fi

cd "$INSTALL_DIR"

# 2. Ensure Python 3.10+ (using existing Python, Homebrew, or standalone uv).
PYTHON_BIN="$(find_python || true)"
UV_BIN="$(find_uv || true)"

if [[ -z "$PYTHON_BIN" && -z "$UV_BIN" ]]; then
  if command -v brew >/dev/null 2>&1; then
    echo "==> Python 3.10+ not found. Installing Python with Homebrew..."
    brew install python
    PYTHON_BIN="$(find_python || true)"
  else
    echo "==> Installing standalone uv (to provision Python 3.12 without Homebrew/Xcode)..."
    curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$BIN_DIR" sh
    UV_BIN="$(find_uv || true)"
  fi
fi

if [[ -n "$UV_BIN" && -z "$PYTHON_BIN" ]]; then
  echo "==> Provisioning Python 3.12 via uv..."
  "$UV_BIN" python install 3.12
  "$UV_BIN" venv --python 3.12 .venv
elif [[ -n "$PYTHON_BIN" ]]; then
  echo "==> Using Python: $("$PYTHON_BIN" --version) ($PYTHON_BIN)"
  if [[ ! -d ".venv" ]]; then
    echo "==> Creating isolated environment..."
    "$PYTHON_BIN" -m venv .venv
  fi
else
  echo "Error: Could not locate or install Python 3.10+." >&2
  exit 1
fi

echo "==> Installing DayVault dependencies..."
if [[ -n "$UV_BIN" ]]; then
  "$UV_BIN" pip install --python .venv/bin/python -e . --quiet
else
  .venv/bin/python -m pip install --upgrade pip --quiet
  .venv/bin/pip install -e . --quiet
fi

ln -sf "$INSTALL_DIR/.venv/bin/dayvault" "$BIN_DIR/dayvault"

if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
  echo "==> Note: Add $BIN_DIR to your PATH to run 'dayvault' from anywhere:"
  echo "    export PATH=\"$BIN_DIR:\$PATH\""
fi

if [[ "$NO_LAUNCH" == "1" ]]; then
  echo "==> Installation complete. Start anytime with: $BIN_DIR/dayvault"
  exit 0
fi

echo "==> Starting DayVault in the background..."
exec "$INSTALL_DIR/.venv/bin/dayvault" install-daemon --open
