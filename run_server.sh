#!/usr/bin/env bash
# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

# Starts the server side: the Mosquitto broker (if it isn't running already) and then the Flask app,
# which also runs YOLO and the Telegram bot.
# Usage: ./run_server.sh   (works from any folder)

set -e
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

if [ ! -f .env ]; then
    echo "WARNING: .env not found. Copy .env.example to .env and fill in your keys."
fi
mkdir -p frames

# --- Mosquitto (our config listens on 0.0.0.0:1883 so the ESP32s can reach it) ---
MOSQ_PID=""
if lsof -nP -iTCP:1883 -sTCP:LISTEN >/dev/null 2>&1; then
    echo "Mosquitto already listening on :1883"
else
    MOSQ_BIN="$(command -v mosquitto || echo /opt/homebrew/opt/mosquitto/sbin/mosquitto)"
    if [ -x "$MOSQ_BIN" ]; then
        "$MOSQ_BIN" -c server/mosquitto.conf &
        MOSQ_PID=$!
        echo "Started Mosquitto (pid $MOSQ_PID)"
        trap '[ -n "$MOSQ_PID" ] && kill $MOSQ_PID 2>/dev/null' EXIT
    else
        echo "WARNING: mosquitto not installed (brew install mosquitto). MQTT disabled."
    fi
fi

# --- Server addresses for the cameras ---
echo "Cameras can reach this laptop at:"
echo "  mDNS: $(scutil --get LocalHostName 2>/dev/null).local"
echo "  IP:   $(ipconfig getifaddr en0 2>/dev/null || echo '?')"

PY="python3"
[ -x venv/bin/python ] && PY="venv/bin/python"
echo "Starting Flask server..."
"$PY" server/app.py
