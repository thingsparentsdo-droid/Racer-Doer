#!/usr/bin/env bash
set -euo pipefail

if ! command -v python3 >/dev/null 2>&1; then
    if ! command -v brew >/dev/null 2>&1; then
        /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    fi
    brew install python@3.14
fi

INSTALLER_URL="https://raw.githubusercontent.com/thingsparentsdo-droid/racer-doer/main/installer.py"
TEMP_INSTALLER="$(mktemp)"
trap 'rm -f "$TEMP_INSTALLER"' EXIT
curl -fsSL "$INSTALLER_URL" -o "$TEMP_INSTALLER"
exec python3 "$TEMP_INSTALLER" "$@"
