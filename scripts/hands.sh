#!/usr/bin/env bash
# Run this machine as a second pair of hands for an Atlas brain running somewhere else.
#
# No microphone, no HUD, no Claude session: just the tool server, bound to this machine's
# Tailscale address and guarded by a token, so the brain on the other machine can drive this
# screen, these windows and these files as well as its own.
#
#   ./scripts/hands.sh
#
# The first run prints the block to paste into the BRAIN machine's config.local.yaml.
set -euo pipefail
cd "$(dirname "$0")/.."

# Stay the same version as the laptop: fast-forward from GitHub, never over local work (as run.ps1 does
# there). The desktop app restarts itself on a pull that changes its code; a new Electron version also
# needs its packages and a rebuild, done here, and only if the app is installed.
before=$(git rev-parse HEAD 2>/dev/null || true)
if git fetch origin main --quiet 2>/dev/null; then git merge --ff-only origin/main --quiet 2>/dev/null || true; fi
if [ -d "$HOME/Applications/Atlas.app" ] && [ -n "$before" ] && ! git diff --quiet "$before" HEAD -- desktop/package.json desktop/package-lock.json 2>/dev/null; then
  (cd desktop && npm ci --no-audit --no-fund >/dev/null 2>&1 && node build.js --start >/dev/null 2>&1) || true
fi

# The Mac App Store build keeps its CLI inside the app bundle rather than on PATH.
TS=""
for c in tailscale /Applications/Tailscale.app/Contents/MacOS/Tailscale \
         /opt/homebrew/bin/tailscale /usr/local/bin/tailscale; do
  if command -v "$c" >/dev/null 2>&1 || [ -x "$c" ]; then TS="$c"; break; fi
done
if [ -z "$TS" ]; then
  echo "Tailscale isn't installed. The tool server refuses to bind to every interface, so it is"
  echo "required: brew install --cask tailscale   (or https://tailscale.com/download)"
  exit 1
fi

IP="$("$TS" ip -4 2>/dev/null | head -1 || true)"
if [ -z "$IP" ]; then
  echo "Tailscale is installed but not connected. Open it and sign in, or run: $TS up"
  exit 1
fi

command -v uv >/dev/null 2>&1 || { echo "uv is not installed: https://docs.astral.sh/uv/"; exit 1; }
echo "Syncing dependencies (first run takes a few minutes)…"
uv sync --quiet

PORT="${ATLAS_REMOTE_PORT:-8766}"
echo "Starting the tool server on ${IP}:${PORT}…"
ATLAS_REMOTE_PORT="$PORT" uv run python -m atlas.tools_server --remote &
PID=$!
trap 'kill $PID 2>/dev/null || true' EXIT INT TERM

# The token is written on the server's first run, so wait for the file rather than guessing a
# sleep -- a cold start on a new machine is a lot slower than a warm one.
TOKEN=""
for _ in $(seq 1 40); do
  if [ -f data/remote_tools.json ]; then
    TOKEN="$(python3 -c "import json;print(json.load(open('data/remote_tools.json'))['token'])" 2>/dev/null || true)"
    [ -n "$TOKEN" ] && break
  fi
  kill -0 $PID 2>/dev/null || { echo "The tool server stopped. Scroll up for the reason."; exit 1; }
  sleep 0.5
done
[ -n "$TOKEN" ] && echo "" || { echo "Could not read the token from data/remote_tools.json"; exit 1; }

NAME="$(scutil --get ComputerName 2>/dev/null || hostname -s 2>/dev/null || echo mac)"
NAME="$(echo "$NAME" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')"

cat <<INFO
  ----------------------------------------------------------------------
  This machine is serving its hands on ${IP}:${PORT}

  On the BRAIN machine, put this in config.local.yaml and restart Atlas:

hands:
  ${NAME}:
    host: ${IP}
    port: ${PORT}
    token: "${TOKEN}"

  Then say: "what's on screen on the ${NAME}"

  Leave this window running. Ctrl-C stops it.
  ----------------------------------------------------------------------

INFO

wait $PID
