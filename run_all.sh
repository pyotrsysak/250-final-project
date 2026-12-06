#!/usr/bin/env bash
# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

# One command for demo day: checks, keeps the Mac awake, starts Mosquitto + the server, opens the dashboard.
# Usage: ./run_all.sh            (add --no-open to skip opening the browser)
# Ctrl-C stops everything.

set -e
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

OPEN=1
[ "$1" = "--no-open" ] && OPEN=0

echo "=== Did I Forget It? ==="
# --- checks that cost us time before ---
[ -f .env ] || echo "!! .env missing: copy .env.example to .env and add the Telegram + Claude keys."
[ -x venv/bin/python ] || echo "!! venv missing: python3 -m venv venv && venv/bin/pip install -r requirements.txt"
IP="$(ipconfig getifaddr en0 2>/dev/null || true)"
case "$IP" in
    172.20.10.*) echo "Wi-Fi: on the iPhone hotspot ($IP)." ;;
    "")          echo "!! No Wi-Fi address. Join the phone hotspot (2.4 GHz / Maximize Compatibility)." ;;
    *)           echo "!! Wi-Fi is $IP, not the phone hotspot (172.20.10.x). The cameras only know the hotspot,"
                 echo "   so they will show Offline. Join the hotspot first." ;;
esac
# The ESP32-S3 only does 2.4 GHz. A Mac happily joins a 5 GHz hotspot, so "Mac is on the hotspot" isn't enough.
BAND="$(system_profiler SPAirPortDataType 2>/dev/null | awk '/Current Network Information:/{f=1} f&&/Channel:/{print; exit}')"
case "$BAND" in
    *5GHz*|*6GHz*) echo "!! The hotspot is on 5 GHz ($(echo $BAND | sed 's/.*Channel: //')): the cameras can't see it."
                   echo "   iPhone: Settings > Personal Hotspot > turn ON 'Maximize Compatibility', then rejoin the Mac." ;;
    *2GHz*)        echo "Hotspot band: 2.4 GHz, good for the cameras." ;;
esac
PORT_PID="$(lsof -nP -iTCP:8000 -sTCP:LISTEN -t 2>/dev/null || true)"
if [ -n "$PORT_PID" ]; then
    echo "!! Something is already serving on :8000 (pid $PORT_PID): probably the server is already running."
    echo "   Stop it first (kill $PORT_PID) or just open http://localhost:8000"
    exit 1
fi

echo
echo "Dashboard: http://localhost:8000   (other devices on the hotspot: http://${IP:-<laptop-ip>}:8000)"
echo "Telegram:  /status, /snap, /away, /home   ·   Ctrl-C here stops everything"
echo

if [ "$OPEN" = 1 ]; then
    ( for _ in $(seq 1 40); do
          curl -s -o /dev/null http://localhost:8000/api/away 2>/dev/null && { open http://localhost:8000; break; }
          sleep 1
      done ) &
fi

# caffeinate -i: the Mac must not idle-sleep mid-demo (a sleeping laptop = cameras "offline",
# Claude calls stuck for minutes). It lasts exactly as long as the server.
exec caffeinate -i ./run_server.sh
