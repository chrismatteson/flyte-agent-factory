#!/usr/bin/env bash
set -euo pipefail

# These packages are built for Debian 12 amd64; mixing them with other distributions' libraries is unsafe.
# shellcheck source=/dev/null
. /etc/os-release
if [[ $ID != debian || $VERSION_ID != 12 || $(dpkg --print-architecture) != amd64 ]]; then
  echo 'browser test setup requires Debian 12 amd64' >&2
  exit 1
fi
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
cache="$HOME/.cache/factory-browser"
mkdir -p "$cache/debs" "$cache/root" "$cache/font-cache"
dir=$(mktemp -d "$cache/debs/download.XXXXXXXX")
trap 'rm -rf "$dir"' EXIT
mapfile -t packages < <(cut -d ' ' -f 1 "$here/debian-bookworm-amd64.lock")
(cd "$dir" && apt-get download "${packages[@]}")
while read -r package digest; do
  deb=("$dir/${package%%=*}_"*.deb)
  printf '%s  %s\n' "$digest" "${deb[0]}" | sha256sum --check --status || {
    echo "checksum mismatch for $package" >&2
    exit 1
  }
  dpkg-deb -x "${deb[0]}" "$cache/root"
done < "$here/debian-bookworm-amd64.lock"
cat > "$cache/fonts.conf" <<FONTCONFIG
<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig><dir>$cache/root/usr/share/fonts</dir><cachedir>$cache/font-cache</cachedir></fontconfig>
FONTCONFIG
npm install --prefix "$cache/mcp" @playwright/mcp@0.0.83
export PLAYWRIGHT_BROWSERS_PATH="$cache/browsers"
node "$cache/mcp/node_modules/playwright-core/cli.js" install chromium
