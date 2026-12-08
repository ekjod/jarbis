#!/bin/bash
# Start the dashboard. Run:  bash ~/Desktop/job-assistant/start.sh   (or double-click "Job Assistant.command")
# While it runs: Gmail every 2 hours (08:00-22:00), career pages at 10:00 and 17:00, and in auto mode the
# send rounds every 30 minutes. The Mac is kept awake while it's on charger; if the dashboard ever stops on
# an error it starts again by itself. Press Ctrl+C to stop it.
cd "$(dirname "$0")"
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
source .venv/bin/activate
mkdir -p data/logs
# the port from config.yaml (server: port:), 8000 if it isn't there (8 Dec 2026: friends' installs may differ)
PORT="$(awk '/^server:/{s=1;next} s&&/^[^ #]/{s=0} s&&/^ +port:/{print $2; exit}' config.yaml 2>/dev/null)"
PORT="${PORT:-8000}"
if curl -s -m 2 "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then
  echo "The Job Assistant is already running: opening it."
  [ -n "$JOB_ASSISTANT_NO_OPEN" ] || open "http://127.0.0.1:$PORT"
  exit 0
fi
echo "Opening http://127.0.0.1:$PORT - keep this window open; press Ctrl+C to stop."
[ -n "$JOB_ASSISTANT_NO_OPEN" ] || ( sleep 3; open "http://127.0.0.1:$PORT" ) &   # not when started at login
# caffeinate: -s keeps the Mac awake while on charger, -i stops idle sleep (on battery it sleeps as usual).
exec /usr/bin/caffeinate -s -i /bin/bash -c '
  trap "exit 0" INT TERM
  while true; do
    python -m app.cli serve
    code=$?
    [ "$code" -eq 0 ] && exit 0
    if [ "$code" -eq 75 ]; then
      echo "$(date "+%Y-%m-%d %H:%M")  restarting to load an update" | tee -a data/logs/restarts.log
      sleep 3; continue
    fi
    echo "$(date "+%Y-%m-%d %H:%M")  the dashboard stopped (code $code); starting it again in 15 seconds" | tee -a data/logs/restarts.log
    sleep 15
  done'
