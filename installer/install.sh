#!/bin/bash
# Installs (or updates) Jarbis on this Mac. Run by "Install Jarbis.app"; nothing to type.
# 8 Dec 2026, overhaul Stage 2 step 4.
#
#   1. copies Jarbis to ~/Jarbis (an update keeps your profile, data, passwords and settings there)
#   2. gets Python 3.12 and Jarbis's packages, inside ~/Jarbis only (with uv, a free Python manager)
#   3. makes your settings file and database
#   4. starts Jarbis whenever you log in, and keeps it running (a login service; it never runs as admin)
#   5. adds "Jarbis" to your Applications folder (~/Applications) and opens the Setup page
#
# For trying it out: JARBIS_HOME (where to install), JARBIS_PORT, JARBIS_NO_AUTOSTART=1, JARBIS_NO_OPEN=1.
# The Update button (app/updater.py) runs this same script from the new download, with JARBIS_HOME set.
set -euo pipefail

SRC="$(cd "$(dirname "$0")/.." && pwd)"           # the unzipped download
DEST="${JARBIS_HOME:-$HOME/Jarbis}"
TOOLS="$DEST/.tools"
LABEL="com.jarbis.app"
LOG="${TMPDIR:-/tmp}/jarbis-install.log"
say() { echo "▸ $*"; }
fail() { echo "✖ $*" >&2; exit 1; }

[ "$(uname)" = "Darwin" ] || fail "This installer is for a Mac."
case "$DEST" in
  "$HOME/Desktop"*|"$HOME/Documents"*|"$HOME/Downloads"*)
    fail "Jarbis can't live in Desktop, Documents or Downloads (macOS stops it starting by itself there)." ;;
esac
[ -f "$SRC/app/main.py" ] || fail "The Jarbis files aren't next to the installer. Unzip the download first."

# ---- 1. copy -----------------------------------------------------------------------------------------------------
UPDATE=0
[ -f "$DEST/config.yaml" ] && UPDATE=1
say "$( [ $UPDATE = 1 ] && echo "Updating Jarbis in" || echo "Installing Jarbis in") $DEST"
mkdir -p "$DEST"
if [ "$SRC" != "$DEST" ]; then
  # never copied over: your profile, data, passwords, settings and the Python setup
  rsync -a --delete \
    --exclude '/profile/' --exclude '/data/' --exclude '/secrets/' --exclude '/config.yaml' \
    --exclude '/.venv/' --exclude '/.tools/' --exclude '/backups/' \
    "$SRC/" "$DEST/"
fi
cd "$DEST"
mkdir -p data/logs data/cvs profile secrets
chmod 700 secrets

# ---- 2. Python and packages -----------------------------------------------------------------------------------------
export UV_PYTHON_INSTALL_DIR="$TOOLS/python" UV_CACHE_DIR="$TOOLS/cache"
UV="$TOOLS/bin/uv"
if [ ! -x "$UV" ]; then
  say "Getting uv (a free Python manager), into $TOOLS only"
  mkdir -p "$TOOLS/bin"
  curl -LsSf https://astral.sh/uv/install.sh | env UV_UNMANAGED_INSTALL="$TOOLS/bin" INSTALLER_NO_MODIFY_PATH=1 sh >>"$LOG" 2>&1 \
    || fail "Couldn't download uv. Check the internet connection and try again (details: $LOG)."
fi
if [ ! -x .venv/bin/python ]; then
  say "Getting Python 3.12 (a minute or two the first time)"
  "$UV" venv --python 3.12 .venv >>"$LOG" 2>&1 || fail "Couldn't set up Python (details: $LOG)."
fi
say "Installing Jarbis's packages"
"$UV" pip install --python .venv/bin/python -q -r requirements.txt >>"$LOG" 2>&1 \
  || fail "Couldn't install the packages (details: $LOG)."

# ---- 3. settings and database ---------------------------------------------------------------------------------------
if [ ! -f config.yaml ]; then
  cp installer/config.example.yaml config.yaml
  say "Made your settings file"
fi
if [ -n "${JARBIS_PORT:-}" ]; then
  .venv/bin/python -c "from app.config_edit import set_value; set_value('config.yaml', 'server.port', '$JARBIS_PORT')"
fi
PORT="$(awk '/^server:/{s=1;next} s&&/^[^ #]/{s=0} s&&/^ +port:/{print $2; exit}' config.yaml)"
PORT="${PORT:-8000}"
.venv/bin/python -m app.cli migrate >>"$LOG" 2>&1 || fail "Couldn't make the database (details: $LOG)."
[ -d "/Applications/Google Chrome.app" ] || [ -d "$HOME/Applications/Google Chrome.app" ] || \
  echo "! Google Chrome isn't installed. Jarbis fills job forms in Chrome: get it from google.com/chrome."

# ---- 4. start at login, keep running ---------------------------------------------------------------------------------
PL="$HOME/Library/LaunchAgents/$LABEL.plist"
if [ $UPDATE = 1 ] && [ -f "$PL" ]; then
  say "Jarbis keeps starting by itself when you log in"   # an update leaves the login service alone (it's running us)
elif [ -z "${JARBIS_NO_AUTOSTART:-}" ]; then
  mkdir -p "$HOME/Library/LaunchAgents"
  cat > "$PL" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$DEST/start.sh</string></array>
  <key>EnvironmentVariables</key><dict><key>JOB_ASSISTANT_NO_OPEN</key><string>1</string></dict>
  <key>WorkingDirectory</key><string>$DEST</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>StandardOutPath</key><string>$DEST/data/logs/jarbis.log</string>
  <key>StandardErrorPath</key><string>$DEST/data/logs/jarbis.log</string>
</dict></plist>
PLIST
  launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
  launchctl bootstrap "gui/$(id -u)" "$PL" >>"$LOG" 2>&1 || launchctl load "$PL" >>"$LOG" 2>&1 || true
  say "Jarbis now starts by itself when you log in"
elif ! curl -s -m 2 "http://127.0.0.1:${JARBIS_PORT:-8000}/healthz" >/dev/null 2>&1; then
  ( JOB_ASSISTANT_NO_OPEN=1 nohup bash start.sh >>data/logs/jarbis.log 2>&1 & )
fi

# ---- 5. the Jarbis app, and the Setup page -------------------------------------------------------------------------
APPS="$HOME/Applications"
if [ -z "${JARBIS_NO_AUTOSTART:-}" ] && [ ! -d "$HOME/Applications/Jarbis.app" -o $UPDATE = 0 ] && command -v osacompile >/dev/null 2>&1; then
  mkdir -p "$APPS"
  rm -rf "$APPS/Jarbis.app"
  osacompile -o "$APPS/Jarbis.app" -e "do shell script \"curl -s -m 2 http://127.0.0.1:$PORT/healthz >/dev/null || launchctl kickstart gui/\$(id -u)/$LABEL; sleep 2\"" \
             -e "open location \"http://127.0.0.1:$PORT\"" >>"$LOG" 2>&1 \
    && say "Added Jarbis to your Applications folder: open it any time to see your dashboard" || true
fi
[ $UPDATE = 1 ] && touch data/restart-requested     # a running Jarbis restarts into the new version when idle
say "Starting Jarbis"
for _ in $(seq 1 60); do
  curl -s -m 2 "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1 && break
  sleep 2
done
curl -s -m 2 "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1 || fail "Jarbis didn't start (details: $DEST/data/logs/jarbis.log)."
echo "✔ Jarbis is running at http://127.0.0.1:$PORT"
[ -n "${JARBIS_NO_OPEN:-}" ] || open "http://127.0.0.1:$PORT/setup"
