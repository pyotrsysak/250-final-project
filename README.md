# Did I Forget It? — 3-Camera Home Monitor (EE 250 Final Project)

**Team:** _Name A_ (firmware/hardware), _Name B_ (server/bot/dashboard)

Three ESP32-S3 camera nodes watch zones of a room and upload frames only when the scene changes.
A laptop server runs YOLO + a vision LLM, logs every state change in SQLite, and sends a Telegram
alert with a photo when you leave and forget a "take-with" item. A Flask dashboard shows live views,
zones, events and metrics. _(Full README completed in M9.)_

## Quick start (server, macOS)
```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # fill in Telegram token/IDs + Anthropic key
brew install mosquitto
./run_server.sh                 # starts Mosquitto + Flask/YOLO/bot -> http://localhost:8000
python tools/fake_cam.py --cam 3 --mode change   # optional: simulated camera (webcam)
```
Windows / without the script: `mosquitto -c server/mosquitto.conf -v` in one terminal, `python server/app.py` in another.

## Firmware (ESP32-S3-CAM)
See `firmware/cam_node/`. Copy `config.example.h` → `config.h`, set `CAM_ID`, Wi-Fi, server host.
Board: **ESP32S3 Dev Module**, PSRAM **OPI PSRAM**, Flash **16MB**, USB CDC On Boot **Enabled**.

## AI use
Portions of this project were written with assistance from Claude (Anthropic); every source file
carries an acknowledgment header. All code was reviewed and tested by the team.
