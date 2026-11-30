#!/bin/bash
# Double-clickable installer for Atlas on macOS.
#
# Does everything the README asks a person to do by hand: clears the quarantine flag that
# stops a downloaded script running, copies the app into the home folder, installs uv if it
# is missing, and hands over to setup.sh for the questions and the dependency download.
#
# The first launch needs RIGHT-CLICK -> Open rather than a double-click, because macOS
# refuses to run an unsigned script that arrived from another machine. Nothing here needs
# your password: everything installs into your home folder, not the system.

set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/Atlas"
BOLD=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; GRN=$'\033[32m'; YEL=$'\033[33m'; OFF=$'\033[0m'

say()  { printf '%s\n' "$*"; }
step() { printf '\n%s==>%s %s%s\n' "$GRN" "$OFF" "$BOLD" "$*$OFF"; }
warn() { printf '%s !  %s%s\n' "$YEL" "$*" "$OFF"; }
die()  { printf '\n%s X  %s%s\n\n' "$RED" "$*" "$OFF"; printf 'Press Return to close.\n'; read -r _; exit 1; }

clear
say "${BOLD}  ATLAS INSTALLER${OFF}"
say "${DIM}  Installs to $DEST. Nothing goes into system folders and no password is needed.${OFF}"

# ---------------------------------------------------------------- 1. quarantine
# Files that arrive in a zip from another machine are flagged, and macOS then refuses to
# execute them with "Operation not permitted". Strip it from the payload before we copy.
step "Clearing the downloaded-file flag"
xattr -dr com.apple.quarantine "$HERE" 2>/dev/null
say "    done"

# ---------------------------------------------------------------- 2. payload
[ -d "$HERE/Atlas" ] || die "Can't find the Atlas folder next to this installer.
   Unzip the whole download first, then run this from inside the unzipped folder."

step "Copying Atlas to $DEST"
if [ -d "$DEST" ]; then
    warn "$DEST already exists - updating it, keeping your settings and data"
    # Preserve config.local.yaml and data/: those are the user's, not ours.
    /usr/bin/rsync -a --exclude 'config.local.yaml' --exclude 'data/' --exclude '.venv/' \
        "$HERE/Atlas/" "$DEST/" || die "Copy failed."
else
    /bin/cp -R "$HERE/Atlas" "$DEST" || die "Copy failed."
fi
chmod +x "$DEST/scripts/"*.sh 2>/dev/null
say "    done"

# ---------------------------------------------------------------- 2b. updates
# Link the copy to the public repo so run.sh can fast-forward it on every launch. The files are
# the same as the repo's; resetting to it only adds the history and evens out line endings.
UPDATE_REPO="https://github.com/k4ranC/atlas.git"
step "Turning on automatic updates"
if [ -d "$DEST/.git" ]; then
    say "    already on"
elif xcode-select -p >/dev/null 2>&1 && command -v git >/dev/null 2>&1; then
    ( cd "$DEST" && git init -q && git remote add origin "$UPDATE_REPO"         && git fetch -q origin main && git reset -q --hard origin/main && git branch -q -M main         && git branch -q --set-upstream-to=origin/main main )         && say "    done" || { rm -rf "$DEST/.git"; warn "couldn't reach the update server - Atlas works, it just won't update itself"; }
else
    warn "git isn't installed, so Atlas won't update itself. To fix: run  xcode-select --install  then this installer again"
fi

# ---------------------------------------------------------------- 3. prerequisites
step "Checking what's already installed"

if command -v uv >/dev/null 2>&1; then
    say "    uv      ${GRN}found${OFF}"
else
    say "    uv      ${YEL}missing - installing (no password needed)${OFF}"
    curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1
    # The installer puts it here and edits your shell profile, which this shell has
    # already read, so add it to PATH for the rest of this run.
    export PATH="$HOME/.local/bin:$PATH"
    if command -v uv >/dev/null 2>&1; then
        say "    uv      ${GRN}installed${OFF}"
    else
        die "uv did not install. Try it by hand in Terminal:
     curl -LsSf https://astral.sh/uv/install.sh | sh"
    fi
fi

NEED=""
command -v node   >/dev/null 2>&1 && say "    node    ${GRN}found${OFF}"   || say "    node    ${DIM}not found (only needed to install claude with npm)${OFF}"
command -v claude >/dev/null 2>&1 && say "    claude  ${GRN}found${OFF}" || { say "    claude  ${RED}missing${OFF}"; NEED="$NEED claude"; }

if [ -n "$NEED" ]; then
    say ""
    warn "Two things have to be installed by hand first:"
    say ""
    say "   1. ${BOLD}Node.js${OFF} - download the LTS installer from ${BOLD}https://nodejs.org${OFF}"
    say "      and run it (it will ask for your password - that's Apple's installer, not us)."
    say ""
    say "   2. Then open ${BOLD}Terminal${OFF} and run:"
    say "      ${BOLD}npm install -g @anthropic-ai/claude-code${OFF}"
    say ""
    say "   Then run this installer again. Everything so far has been kept."
    say ""
    printf 'Press Return to close.\n'
    read -r _
    exit 0
fi

# ---------------------------------------------------------------- 4. hand over to setup
step "Running setup"
say "${DIM}    A few questions, then it downloads what it needs. That part takes a while.${OFF}"
say ""
cd "$DEST" || die "Cannot enter $DEST"
/bin/bash "$DEST/scripts/setup.sh"

say ""
say "${BOLD}  One last thing${OFF}"
say "  Atlas needs three permissions macOS will not grant on its own."
say "  Open ${BOLD}System Settings > Privacy & Security${OFF} and switch ${BOLD}Terminal${OFF} on under:"
say "      Microphone         - so it can hear you"
say "      Screen Recording   - so it can see your screen"
say "      Accessibility      - so it can click, type and move windows"
say ""
say "  Then double-click ${BOLD}Atlas${OFF} on your Desktop and say: ${BOLD}Hey Atlas${OFF}"
say ""
printf 'Press Return to close.\n'
read -r _
