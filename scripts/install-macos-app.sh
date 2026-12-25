#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL_DIR="${OPENCHRONICLE_APP_INSTALL_DIR:-/Applications}"
SOURCE_ARCHIVE="${ROOT_DIR}/dist/OpenChronicle.app.zip"
DEST_APP="${INSTALL_DIR}/OpenChronicle.app"

require_fresh_app() {
  if [[ -e "${DEST_APP}" || -L "${DEST_APP}" ]]; then
    echo "Refusing to replace an existing OpenChronicle.app. See docs/release-safety.md" >&2
    exit 1
  fi
  if pgrep -x OpenChronicle >/dev/null; then
    echo "OpenChronicle is running. Leaving the current app and backend alone." >&2
    exit 1
  fi
}

require_fresh_app
"${ROOT_DIR}/scripts/build-macos-app.sh"

mkdir -p "${INSTALL_DIR}"
staging="$(mktemp -d "${INSTALL_DIR}/.openchronicle.XXXXXXXX")"
trap 'rm -rf -- "${staging}"' EXIT
ditto -x -k --norsrc --noextattr --noqtn --noacl "${SOURCE_ARCHIVE}" "${staging}"
xattr -cr "${staging}/OpenChronicle.app"
codesign --verify --deep --strict --verbose=2 "${staging}/OpenChronicle.app"
require_fresh_app
mv -n "${staging}/OpenChronicle.app" "${INSTALL_DIR}/"
if [[ -e "${staging}/OpenChronicle.app" ]]; then
  echo "App destination is already in use." >&2
  exit 1
fi
echo "Installed ${DEST_APP}"
if ! pgrep -x OpenChronicle >/dev/null; then
  echo "Opening OpenChronicle. Grant permissions to OpenChronicle.app."
  open "${DEST_APP}"
fi
