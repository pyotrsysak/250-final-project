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
# Network: the cameras know the iPhone hotspot (and, if set in config.h, the home Wi-Fi, which they prefer).
# The ESP32-S3 only does 2.4 GHz, and a Mac happily joins a 5 GHz hotspot, so "Mac is on the hotspot" isn't
# enough. A printed warning scrolled away under the server log twice, so a 5 GHz hotspot now stops here.
net_problem() {   # prints what's wrong and returns 0 (true) if the cameras can't reach this Mac
    IP="$(ipconfig getifaddr en0 2>/dev/null || true)"
    case "$IP" in
        172.20.10.*) ;;
        "") echo "!! No Wi-Fi address. Join the home Wi-Fi or the phone hotspot."; return 0 ;;
        *)  echo "Wi-Fi: $IP (not the phone hotspot). Fine if this is the home Wi-Fi in the cameras' config.h"
            echo "   (WIFI2_SSID); cameras that only know the hotspot will show Offline."
            return 1 ;;
    esac
    BAND="$(system_profiler SPAirPortDataType 2>/dev/null | awk '/Current Network Information:/{f=1} f&&/Channel:/{print; exit}')"
    case "$BAND" in
        *5GHz*|*6GHz*)
            echo "!! The hotspot is on 5 GHz ($(echo $BAND | sed 's/.*Channel: //')): the cameras can't see it."
            echo "   iPhone: Settings > Personal Hotspot > turn ON 'Maximize Compatibility'."
            echo "   The Mac drops off and rejoins by itself (if not, rejoin it from the Wi-Fi menu)."
            return 0 ;;
    esac
    echo "Wi-Fi: iPhone hotspot ($IP), ${BAND##*Channel: } — good for the cameras."
    return 1
}
while net_problem; do
    read -r -p "   Fix it, then press Enter to check again (s + Enter = start anyway): " ans || break
    [ "$ans" = s ] && break
    echo
done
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

# 60 s after start, say which cameras have checked in (a camera that just got power needs ~20-40 s to boot,
# join Wi-Fi and find the server), so a missing one is obvious instead of buried in the log.
( sleep 60
  curl -s http://localhost:8000/api/cameras 2>/dev/null | venv/bin/python -c '
import json, sys, time
cams = json.load(sys.stdin); now = time.time()
on  = [c["name"] for c in cams if c.get("last_seen") and now - c["last_seen"] < 30]
off = [c["name"] for c in cams if c["name"] not in on]
print("\n=== Cameras online: " + (", ".join(on) or "NONE") + ("   offline: " + ", ".join(off) if off else "") + " ===")
if off: print("    offline = not powered, or it cannot see this network (hotspot: 2.4 GHz / Maximize Compatibility). Power-cycle it.\n")
' 2>/dev/null || true ) &

# caffeinate -i: the Mac must not idle-sleep mid-demo (a sleeping laptop = cameras "offline",
# Claude calls stuck for minutes). It lasts exactly as long as the server.
exec caffeinate -i ./run_server.sh
