#!/bin/bash
# First-run setup for Atlas on macOS. Answers a few questions, writes config.local.yaml, installs
# dependencies and makes the double-clickable launcher. Safe to run again to change your answers.
#
#   bash scripts/setup.sh
set -u

cd "$(cd "$(dirname "$0")/.." && pwd)" || exit 1
ROOT="$(pwd)"

ask() {  # ask "prompt" "default"
    local reply
    if [ -n "${2:-}" ]; then read -r -p "$1 [$2]: " reply; else read -r -p "$1: " reply; fi
    echo "${reply:-${2:-}}"
}
askyn() {  # askyn "prompt" y|n
    local reply d="${2:-y}"
    if [ "$d" = "y" ]; then read -r -p "$1 (Y/n): " reply; else read -r -p "$1 (y/N): " reply; fi
    reply="$(echo "${reply:-$d}" | tr '[:upper:]' '[:lower:]')"
    [ "${reply:0:1}" = "y" ] && echo true || echo false
}

echo
echo "  ATLAS SETUP (macOS)"
echo "  Answer a few questions. Press Enter to accept the default in brackets."
echo

# ---------------------------------------------------------------- prerequisites
for tool in uv claude; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        case "$tool" in
            uv)     echo "Missing 'uv'.     Install: curl -LsSf https://astral.sh/uv/install.sh | sh"
                    echo "                  then close this Terminal window and open a new one." ;;
            node)   echo "Missing 'node'.   Install the macOS .pkg from https://nodejs.org (LTS)." ;;
            claude) echo "Missing 'claude'. Install: npm install -g @anthropic-ai/claude-code" ;;
        esac
        [ "$(askyn "Carry on anyway?" n)" = "true" ] || exit 1
    fi
done

# ---------------------------------------------------------------- questions
NAME=$(ask "What should Atlas call you?" "$(id -F 2>/dev/null || whoami)")
ADDR=$(ask "How should it address you now and then (sir / boss / your name)?" "sir")
CITY=$(ask "Which city are you usually in? (weather fallback; it follows your phone once set up)" "London")

echo
echo "Looking up $CITY..."
LAT=51.5072; LON=-0.1276; TZ="Europe/London"
GEO=$(curl -fsS -m 15 "https://geocoding-api.open-meteo.com/v1/search?name=$(printf %s "$CITY" | sed 's/ /%20/g')&count=1" 2>/dev/null || echo "")
if [ -n "$GEO" ] && echo "$GEO" | grep -q '"latitude"'; then
    LAT=$(echo "$GEO" | sed -n 's/.*"latitude":\([-0-9.]*\).*/\1/p' | head -1)
    LON=$(echo "$GEO" | sed -n 's/.*"longitude":\([-0-9.]*\).*/\1/p' | head -1)
    TZ=$(echo  "$GEO" | sed -n 's/.*"timezone":"\([^"]*\)".*/\1/p' | head -1)
    echo "  found $CITY ($TZ)"
else
    echo "  couldn't find it; using London. Edit config.local.yaml later."
fi

VOICE=$(ask "Voice (en-GB-RyanNeural British male, en-GB-SoniaNeural British female, en-US-GuyNeural US male)" "en-GB-RyanNeural")

NAMES="\"$NAME\", \"Atlas\""
EXTRA=$(ask "Other names Atlas should hear correctly (comma separated, e.g. partner, siblings)" "")
if [ -n "$EXTRA" ]; then
    IFS=',' read -ra PARTS <<< "$EXTRA"
    for pnm in "${PARTS[@]}"; do
        pnm="$(echo "$pnm" | sed 's/^ *//;s/ *$//')"
        [ -n "$pnm" ] && NAMES="$NAMES, \"$pnm\""
    done
fi

echo
NTFY="null"
if [ "$(askyn "Send notifications to your phone? (free, via the ntfy app)" y)" = "true" ]; then
    SUGGEST="atlas-$(LC_ALL=C tr -dc 'a-z0-9' </dev/urandom | head -c 16)"
    NTFY="\"$(ask "  Private topic name (keep it secret; subscribe to it in the ntfy app)" "$SUGGEST")\""
fi

echo
echo "Which accounts should Atlas use?"
WHATSAPP=$(askyn "  WhatsApp Desktop?" y)
ICLOUD=$(askyn "  iCloud mail, calendar and reminders?" y)
# Outlook needs Windows COM to read the desktop app; there is no equivalent on macOS.
echo "  Work/school Outlook: not available on macOS (it needs the Windows desktop app), so it's off."

# Gmail is off unless asked for: every user has to create their own Google Cloud OAuth client
# for it, which is a 15-minute developer job, not something to default people into.
echo
echo "  Gmail and Google Calendar need you to create a Google Cloud project first"
echo "  (about 15 minutes, see README.md). Most people should skip this."
GOOGLE=$(askyn "  Set up Gmail + Google Calendar anyway?" n)

# ---------------------------------------------------------------- iCloud credentials
# Asking here and writing the file is the difference between iCloud working and a tester
# being told to hand-edit YAML, which nobody does.
APPLE_ID=""; APPLE_PW=""
if [ "$ICLOUD" = "true" ]; then
    echo
    echo "  iCloud needs an app-specific password - your normal Apple password will not work."
    echo "  Make one at account.apple.com -> Sign-In and Security -> App-Specific Passwords."
    if [ "$(askyn "  Have you got one now? (no = skip, set it up later)" y)" = "true" ]; then
        APPLE_ID=$(ask "    Apple ID (your iCloud email)" "")
        APPLE_PW=$(ask "    App-specific password (looks like abcd-efgh-ijkl-mnop)" "")
        if [ -z "$APPLE_ID" ] || [ -z "$APPLE_PW" ]; then
            echo "    Skipped - iCloud stays off until you add it."
            APPLE_ID=""; APPLE_PW=""
        fi
    fi
fi

# ---------------------------------------------------------------- write config.local.yaml
cat > config.local.yaml <<YAML
# Your personal settings. Git-ignored, and overrides config.yaml.
# Written by scripts/setup.sh - edit by hand any time.

user:
  name: "$NAME"
  address_as: "$ADDR"

location:
  city: "$CITY"
  latitude: $LAT
  longitude: $LON
  timezone: "$TZ"

voice:
  edge_voice: "$VOICE"
  mac_voice: Daniel            # the offline fallback voice, used only when there is no internet

speech:
  names: [$NAMES]
  device: cpu                  # no CUDA on a Mac; Apple silicon handles small.en comfortably

phone:
  ntfy_topic: $NTFY

accounts:
  google_enabled: $GOOGLE
  icloud_enabled: $ICLOUD
  outlook_enabled: false
  whatsapp_enabled: $WHATSAPP
YAML
echo
echo "Wrote config.local.yaml"

if [ -n "$APPLE_ID" ] && [ -n "$APPLE_PW" ]; then
    mkdir -p "$ROOT/data"
    cat > "$ROOT/data/secrets.yaml" <<SECRETS
# Credentials. Never committed to git. Keep this file private.
icloud:
  apple_id: "$APPLE_ID"
  app_password: "$APPLE_PW"
SECRETS
    chmod 600 "$ROOT/data/secrets.yaml"
    echo "Wrote data/secrets.yaml (private, readable only by you)"
fi

# ---------------------------------------------------------------- install
echo "Installing Python dependencies (the first run downloads a lot; give it a few minutes)..."
if ! uv sync; then
    echo "uv sync failed. Fix the error above, then run setup again."
    exit 1
fi

# ---------------------------------------------------------------- verify iCloud
if [ -n "$APPLE_ID" ] && [ -n "$APPLE_PW" ]; then
    echo
    echo "Checking those iCloud details..."
    CHECK=$(uv run python -c "import sys; sys.path.insert(0,'.'); from atlas.integrations import icloud; ok, why = icloud.check(); print('OK' if ok else 'FAIL: ' + why)" 2>&1 | tail -1)
    case "$CHECK" in
        OK*) echo "  iCloud signed in." ;;
        *)   echo "  Couldn't sign in to iCloud: $CHECK"
             echo "  The app-specific password is the usual culprit. Fix data/secrets.yaml, or run setup again." ;;
    esac
fi

# ---------------------------------------------------------------- launcher
# The install path is baked in rather than derived from the launcher's own location, because this
# file gets copied to the Desktop, where "the folder I am in" is the Desktop and not Atlas.
cat > "$ROOT/Atlas.command" <<LAUNCH
#!/bin/bash
# Double-click me to start Atlas.
cd "$ROOT" || exit 1
exec "$ROOT/scripts/run.sh" --open-hud
LAUNCH
chmod +x "$ROOT/Atlas.command" "$ROOT/scripts/run.sh"
cp "$ROOT/Atlas.command" "$HOME/Desktop/Atlas.command" 2>/dev/null && echo "Put 'Atlas' on your Desktop"


# ---------------------------------------------------------------- sign in to Claude
# Folded into setup rather than left as a step people forget: this blocks until they
# finish the browser login and type /exit, so setup.sh doesn't finish "done" while the
# brain still can't run.
if command -v claude >/dev/null 2>&1; then
    echo
    echo "Last step: sign in to Claude. A browser window will open - log in with the account"
    echo "you want Atlas to run on (Pro/Max), then type /exit to come back here."
    claude
else
    echo
    echo "'claude' isn't installed, so I can't sign you in now - do it after installing it (see README.md)."
fi

# ---------------------------------------------------------------- what's left
LEFT=()
[ "$NTFY" != "null" ] && LEFT+=("Install the 'ntfy' app on your phone and subscribe to: $(echo "$NTFY" | tr -d '\"')")
[ "$GOOGLE" = "true" ] && LEFT+=("Gmail/Calendar: see 'Gmail + Google Calendar' in README.md")
[ "$ICLOUD" = "true" ] && [ -z "$APPLE_ID" ] && LEFT+=("iCloud: add your Apple ID and app-specific password (run setup again)")

echo
echo "  Done. Grant three permissions in System Settings > Privacy & Security, to the Terminal app:"
echo "        * Microphone      - so Atlas can hear you"
echo "        * Screen Recording - so it can see your screen"
echo "        * Accessibility    - so it can click, type and move windows"
if [ ${#LEFT[@]} -gt 0 ]; then
    echo "  A few other things left:"
    n=1
    for item in "${LEFT[@]}"; do
        echo "   $n. $item"
        n=$((n + 1))
    done
fi
echo
echo "   Then double-click 'Atlas' on your Desktop and say: Hey Atlas"
