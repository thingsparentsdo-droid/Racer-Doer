#!/usr/bin/env bash
set -euo pipefail

INSTALLER_URL="https://raw.githubusercontent.com/thingsparentsdo-droid/racer-doer/main/installer.py"

if ! command -v python3 >/dev/null 2>&1 ||
   ! command -v curl >/dev/null 2>&1; then
    if command -v apt-get >/dev/null 2>&1; then
        sudo apt-get update
        sudo apt-get install -y python3 python3-venv curl
    elif command -v dnf >/dev/null 2>&1; then
        sudo dnf install -y python3 python3-pip curl
    elif command -v pacman >/dev/null 2>&1; then
        sudo pacman -S --needed python python-pip curl
    else
        echo "Python 3.10+ and curl are required." >&2
        exit 1
    fi
fi

TEMP_INSTALLER="$(mktemp)"
trap 'rm -f "$TEMP_INSTALLER"' EXIT
curl -fsSL "$INSTALLER_URL" -o "$TEMP_INSTALLER"
exec python3 "$TEMP_INSTALLER" "$@"
