#!/bin/bash
# Starts Atlas on macOS and relaunches it whenever it asks to restart (exit code 42), e.g. after a
# self-repair or a self-edit. The boot guard runs first and rolls back any change that stops Atlas
# importing, so a bad edit cannot leave it permanently broken.
#
#   ./scripts/run.sh             run here, logs in this window
#   ./scripts/run.sh --open-hud  also open the HUD in the browser once it is up
#   ./scripts/run.sh --quiet     don't open anything (used by the relauncher)
# Normally you just double-click Atlas.command.
set -u

cd "$(cd "$(dirname "$0")/.." && pwd)" || exit 1
export PYTHONUTF8=1

OPEN_HUD=0
QUIET=0
for arg in "$@"; do
    case "$arg" in
        --open-hud|-OpenHud) OPEN_HUD=1 ;;
        --quiet|-Quiet)      QUIET=1 ;;
    esac
done

PORT=$(grep -A 3 '^server:' config.yaml | awk '/port:/ {print $2; exit}')
PORT=${PORT:-8765}

# Already running? Don't fight over the port: show the HUD and leave the running copy alone.
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "Atlas is already running."
    [ "$QUIET" -eq 0 ] && open "http://localhost:$PORT"
    exit 0
fi

# Keep up to date with the repo it was installed from. Fast-forward only: silently does nothing with
# no network, no git, or local edits that would conflict -- it never overwrites anything.
if [ -d .git ] && command -v git >/dev/null 2>&1; then
    before=$(git rev-parse HEAD 2>/dev/null)
    if git fetch origin main --quiet 2>/dev/null; then
        git merge --ff-only origin/main --quiet >/dev/null 2>&1
        if [ -n "$before" ] && [ -n "$(git diff --name-only "$before" HEAD -- uv.lock pyproject.toml 2>/dev/null)" ]; then
            uv sync --quiet >/dev/null 2>&1
        fi
    fi
fi

if [ "$OPEN_HUD" -eq 1 ]; then
    # Open the HUD once the server answers, without blocking the start below.
    (
        for _ in $(seq 1 90); do
            if curl -fsS -m 2 "http://localhost:$PORT/api/status" >/dev/null 2>&1; then
                open "http://localhost:$PORT"
                break
            fi
            sleep 1
        done
    ) &
fi

while true; do
    uv run python scripts/bootguard.py
    uv run python -m atlas.main
    code=$?
    [ "$code" -ne 42 ] && break      # 42 = restart me; anything else = stay down
    echo "Atlas restarting..."
    sleep 2
done
