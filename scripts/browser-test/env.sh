# shellcheck shell=bash
# Source this file so the MCP and Chromium subprocesses inherit these paths.
export PLAYWRIGHT_BROWSERS_PATH="$HOME/.cache/factory-browser/browsers"
export PATH="$HOME/.cache/factory-browser/mcp/node_modules/.bin:$PATH"
export LD_LIBRARY_PATH="$HOME/.cache/factory-browser/root/usr/lib/x86_64-linux-gnu:$HOME/.cache/factory-browser/root/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export FONTCONFIG_FILE="$HOME/.cache/factory-browser/fonts.conf"
