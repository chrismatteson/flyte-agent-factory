#!/usr/bin/env bash
# Source this after installing Chromium; minimal Debian containers lack its libraries and fonts.
set -euo pipefail
if [[ $(uname -s) != Linux ]]; then
  return 0
fi
browser=$1
if [[ ! -f $browser ]]; then
  echo "could not find the installed Chromium binary" >&2
  return 1
fi
if ! ldd "$browser" | grep -q 'not found' && command -v fc-list >/dev/null && [[ -n $(fc-list) ]]; then
  return 0
fi
if ! grep -Eq '^ID=(debian|"debian")$' /etc/os-release 2>/dev/null || ! grep -Eq '^VERSION_ID=(12|"12")$' /etc/os-release 2>/dev/null || [[ $(dpkg --print-architecture) != amd64 ]]; then
  echo "Chromium libraries or fonts are missing; install Playwright's Chromium dependencies and fonts" >&2
  return 1
fi
browser_deps="$HOME/.cache/lane-concurrency/browser-deps-bookworm-amd64"
if [[ ! -f $browser_deps/.complete ]]; then
  (
    stage=$(mktemp -d "${TMPDIR:-/tmp}/browser-deps.XXXXXX")
    trap 'rm -rf "$stage"' EXIT
    mkdir -p "$stage/lists/partial" "$stage/archives/partial" "$stage/debs" "$stage/root"
    apt-get -o "Dir::State::lists=$stage/lists" -o "Dir::Cache::archives=$stage/archives" update
    cd "$stage/debs"
    # Playwright's install-deps needs root. Extract Debian packages instead for the unprivileged test container.
    apt-get -o "Dir::State::lists=$stage/lists" download \
      libnspr4 libnss3 libatk1.0-0 libatk-bridge2.0-0 libdbus-1-3 libx11-6 \
      libxcomposite1 libxdamage1 libxext6 libxfixes3 libxrandr2 libgbm1 libxcb1 \
      libxkbcommon0 libasound2 libatspi2.0-0 libxrender1 libdrm2 libwayland-server0 \
      libxau6 libxdmcp6 libxi6 libcups2 libcairo2 libpango-1.0-0 libavahi-common3 \
      libavahi-client3 libpixman-1-0 libfontconfig1 libfreetype6 libpng16-16 \
      libxcb-shm0 libxcb-render0 libfribidi0 libthai0 libharfbuzz0b libdatrie1 \
      libgraphite2-3 fonts-dejavu-core
    for deb in *.deb; do dpkg-deb -x "$deb" "$stage/root"; done
    cat > "$stage/root/fonts.conf" <<'FONTCONFIG'
<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "fonts.dtd">
<fontconfig>
  <dir prefix="relative">usr/share/fonts</dir>
  <cachedir prefix="xdg">fontconfig</cachedir>
</fontconfig>
FONTCONFIG
    touch "$stage/root/.complete"
    mkdir -p "$(dirname "$browser_deps")"
    rm -rf "$browser_deps"
    mv "$stage/root" "$browser_deps"
  )
fi
export LD_LIBRARY_PATH="$browser_deps/usr/lib/x86_64-linux-gnu:$browser_deps/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export FONTCONFIG_FILE="$browser_deps/fonts.conf"
