# Did I Forget It? — 3-Camera Home Monitor (EE 250 Final Project)

**Team:** [Name 1] (firmware / hardware) · [Name 2] (server / Telegram bot / dashboard)

Three ESP32-S3 camera nodes sit right above the surfaces where things get left behind (desk, nightstand,
door tray). Each camera filters its own video and only uploads a frame when the scene changes (plus one
frame every 5 s as a safety net). A laptop server compares every new frame with a calibrated picture of
the empty surface and asks a vision LLM (Claude) which objects are there that weren't before, logs every
change in SQLite, and runs rules. When you leave home (Telegram live location, or a button) and something
is still on a watched surface, you get a Telegram alert with a photo: "📸 You left your lighter on the
desk!". While you're away, a watched item disappearing or motion in front of a camera is also pushed.
A Flask dashboard shows live views, setup, an event timeline and metrics.

## Features
- **On-device change detection** (ESP32, C++): IDLE → MOTION → SETTLING state machine on 80×60 thumbnails;
  ~97% of captured frames never leave the camera.
- **"Anything new" detection:** each camera is calibrated on its empty surface; any object that wasn't in
  the calibration is reported, named or not (open vocabulary, ~50 standard names such as keys, wallet, pen,
  lighter, notebook).
- **Core items** (default: wallet, keys, ID card) are watched on every camera; each camera can add extras
  or watch "anything left here".
- **Forgotten-item alert on departure** with the camera's photo, once per item on every departure;
  **removal alert** for watched items while away; **intrusion alert** for motion while away (5-minute
  cooldowns for these).
- **Departure from the phone's location** (Telegram live location, 50 m geofence that accounts for GPS accuracy), with `/away` / `/home`
  and a dashboard button as manual overrides.
- **Telegram bot** (works from anywhere, long polling): ask in plain English ("where are my keys?", "is my
  calculator on the desk?", "did I take my wallet?"); if the log says no, it takes a fresh photo and looks
  before answering. Plus `/snap`, `/where`, `/history`, `/status`, …
- **Web dashboard:** Home (every camera: photo, what's on it now, what it reminds you about, edit /
  calibrate; core items; live activity feed), Items (every item ever seen: where it is now or when it was
  taken, with its full brought/taken timeline), History (day-by-day timeline with photos and filters),
  Stats (measured numbers for the write-up).
- Virtual sensor: laptop battery / charging (psutil) → alerts while away.

## Hardware
- 3× FORIOT ESP32-S3-CAM (ESP32-S3-WROOM N16R8: 16 MB flash, 8 MB octal PSRAM, OV3660 camera).
- 1× mini pan-tilt kit with 2× SG90-class micro servos (for cam 1; patrol mode is optional and not part
  of the core system).
- Laptop (macOS) as the server; home Wi-Fi (2.4 GHz band) at home, a phone hotspot (2.4 GHz, iPhone
  "Maximize Compatibility") anywhere else, e.g. the in-class demo.
- USB-C cables and USB chargers (2 A per port recommended).

**Servo wiring (cam 1, optional):** servo red → breadboard 5 V rail, brown → GND rail, orange (signal) →
a free GPIO each (candidates GPIO 14 and 21; check the silkscreen). Board 5 V and GND go to the same rails
(shared ground). Avoid camera pins, PSRAM (35–37), USB (19/20), UART (43/44) and strapping pins
(0, 3, 45, 46). Power from a 2 A charger and move one servo at a time to avoid brownouts.

## Architecture

```
 ESP32-S3 cam 1..3 ──HTTP POST /api/frame (JPEG, on change + every 5 s)──▶ Laptop server (Flask :8000)
        ▲  │                                                               │ YOLOv8n worker (person boxes, hints)
        │  └─MQTT status every 10 s (LWT offline)──▶ Mosquitto :1883 ◀─────┤ zones worker: pixel gate → Claude
        └────MQTT commands (snap, recalibrate, tuning)◀────────────────────┤ rules engine (departure, alerts)
                                                                           │ SQLite (frames, states, events, metrics)
 Phone (Telegram app) ◀──── long polling / push alerts ──── Telegram bot ◀─┘ Flask dashboard (Home/History/Stats)
 Phone live location ───────────────────────────────────▶ geofence (location.py)
```

Each camera captures VGA JPEGs at ~6–7 fps and runs change detection on-device. Frames are sent over
**HTTP** (images are 9–20 KB, too big and too bursty for MQTT); control and status use **MQTT** (small
messages, pub/sub, retained status and a last-will "offline" message for free). On the server, a YOLO worker
thread processes every frame (person boxes for occlusion and alert wording; other COCO labels are passed
to Claude only as unreliable hints). A second worker runs the per-camera logic: a cheap 96×72 pixel diff
decides whether anything changed; only then is Claude asked "which objects are in NOW that are not in the
calibrated BACKGROUND?". The answer becomes the camera's current state; added/removed events are computed
in code. A rules engine (1 s tick) handles away mode, the forgotten-item check (once per item per
departure), intrusion, battery and cooldowns. Alerts go out through Telegram's HTTPS Bot API; the bot itself
uses long polling, so nothing needs port forwarding. Free-text questions: Claude only turns the question into
{intent, items, camera}; the answer comes from SQLite, and a "no" is double-checked with a fresh snap.

### HTTP: camera → server
`POST /api/frame`, body = raw JPEG (must start with `FF D8`, else 400). Reply `200 {"ok":true,"frame_id":N}`
immediately; YOLO and the LLM run asynchronously.

| Header | Meaning |
|---|---|
| `X-Cam-Id` | `1`, `2` or `3` |
| `X-Kind` | `start` / `during` (motion), `settled` (scene still, or the 5 s periodic frame), `snap` (on request), `patrol` |
| `X-Preset` | patrol preset index (cam 1 patrol only, else omitted / 0) |
| `X-Seq` | frame counter since boot |
| `X-Captured`, `X-Sent` | frames captured vs sent since boot → bandwidth saved |

### MQTT topics (Mosquitto on the laptop, port 1883, no auth)
| Topic | Direction | Payload |
|---|---|---|
| `home/cam/{id}/status` | camera → server, every 10 s, retained; last will `{"online":false}` | `{"uptime","rssi","captured","sent","heap",...}` |
| `home/cam/{id}/cmd` | server → camera | `{"snap":true}`, `{"recalibrate":true}`, `{"threshold":0.07}`, `{"pixel_delta":25}`, `{"settle_ms":2000}`, `{"periodic_ms":5000}`, `{"mask":[[x,y,w,h],...]}`, `{"reboot":true}` |
| `home/events` | server → anyone | every logged event as JSON |
| `home/laptop/battery` | server → anyone | `{"pct":80,"charging":true}` |

Camera tunables sent over MQTT are saved in the camera's flash (NVS), so live tuning survives a reboot.

## Setup

### 1. Firmware (each ESP32-S3-CAM)
1. Arduino IDE with the **ESP32 core 3.3.x** (Boards Manager → esp32 by Espressif).
2. Libraries (Library Manager): **PubSubClient** (Nick O'Leary), **ArduinoJson 7** (Benoit Blanchon).
3. Board settings: **ESP32S3 Dev Module**, PSRAM **OPI PSRAM**, Flash Size **16MB**, **USB CDC On Boot: Enabled**,
   Partition **16M Flash (3MB APP/9.9MB FATFS)**.
4. Copy `firmware/cam_node/config.example.h` → `config.h` (gitignored) and set `CAM_ID` (1–3), `WIFI_SSID` /
   `WIFI_PASS` (the phone hotspot), `SERVER_MDNS_NAME` (output of `scutil --get LocalHostName` on the Mac,
   without `.local`) and `SERVER_IP_FALLBACK`. Optional: `WIFI2_SSID` / `WIFI2_PASS` for the home Wi-Fi: the
   camera joins it first when it's in range and falls back to the hotspot otherwise.
5. Flash `firmware/cam_node/cam_node.ino`. If upload fails: hold BOOT, tap RST, release BOOT, upload, then tap RST.
   Camera pin map: `CAMERA_MODEL_ESP32S3_EYE` (in `camera_pins.h`).

### 2. Server (macOS)
```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
brew install mosquitto
cp .env.example .env        # then fill in the keys below
```
`.env` keys (never commit `.env`): `TELEGRAM_BOT_TOKEN` (from @BotFather), `TELEGRAM_ALLOWED_IDS`
(comma-separated user IDs; message the bot once and copy your ID from the "unauthorized user" log line),
`LLM_PROVIDER` (`anthropic` default) + `ANTHROPIC_API_KEY` (or `OPENAI_API_KEY`), optional `LLM_MODEL` /
`LLM_EFFORT`. Rule and detection settings have working defaults: the common ones (`HOME_RADIUS_M`,
`ARRIVE_RADIUS_M`, `ALERT_COOLDOWN_SECONDS`, `MANUAL_AWAY_GRACE_S`, …) are listed in `.env.example`; the rest
(`ZONE_CHANGE_FRAC`, `ZONE_CONFIRM_S`, `ZONE_STALE_CALIB_FRAC`, …) are documented at the top of
`server/zones.py`, `server/rules.py` and `server/location.py`.

## How to run
```bash
./run_all.sh          # checks the network (stops on a 5 GHz hotspot), keeps the Mac awake, starts everything, opens the dashboard
# or
./run_server.sh       # same server start without the extras
```
Dashboard: <http://localhost:8000>. The cameras find the laptop by mDNS name, so a new IP on either
network needs no reflash.

**At home (cameras flashed with `WIFI2_SSID`):** Mac on the home Wi-Fi → `./run_all.sh` → plug in the
cameras → steps 4–6 below. Your phone can leave: alerts, questions and live location go over the internet.

**Startup checklist on the phone hotspot (in class / no home Wi-Fi; every time, in this order):**
1. **iPhone:** Settings → Personal Hotspot → *Allow Others to Join* **on**, *Maximize Compatibility* **on**
   (2.4 GHz; the ESP32-S3 cannot see 5 GHz). Leave that screen open until step 4 is done: the iPhone may
   stop advertising the hotspot once the screen locks.
2. **Mac:** join the hotspot first; it keeps the hotspot alive.
3. **Terminal:** `./run_all.sh`. On the hotspot it refuses to start until it's 2.4 GHz.
4. **Cameras:** plug in (or press reset). Each needs ~20–40 s to boot, join and find the server; 60 s after
   start the script prints `=== Cameras online: … ===`. A camera that stays offline: unplug it, plug it back
   in with the Personal Hotspot screen open.
5. **Dashboard, Home:** every card says **Live**; a "camera moved" warning → clear that surface → **Calibrate**.
   The top bar should say **Home** (press *I'm back* if it says Away).
6. Stop everything: **Ctrl-C** in that Terminal window.

**Without hardware:** `python tools/fake_cam.py --cam 3 --mode change` simulates a camera from the laptop
webcam with the exact firmware protocol (HTTP frames, MQTT status, answers `snap`).

**Measurements:** `python tools/trials.py` guides labeled trials (place / remove an item, no change) and
records what the system detected; `python tools/metrics_report.py` prints the numbers used in the write-up.

## How to use
1. **Network:** Mac and cameras on the same network (home Wi-Fi, or the phone hotspot at 2.4 GHz), cameras
   powered → their cards show "Live" on Home.
2. **Home page, per camera (Edit):** clear the surface → **Calibrate** → wait for "✓ Calibrated" → put things back.
   Name the camera ("desk"; used in alerts). Every camera always reminds you about the **core items**
   (🔔 bar at the top of Home → Edit); per camera, add extras or switch on **Anything left on this surface**
   (every object that wasn't in the calibration). If a camera is moved, its card warns that the picture no
   longer matches the calibration: recalibrate.
3. **Telegram:** `/sethome` and send your current location from home, then **Share My Live Location → until
   I turn it off**. Surely more than 50 m from home (distance minus the GPS uncertainty) = departure, about one building away;
   possibly back within 30 m turns away mode off. Check with `/status` (shows your distance).
4. **Manual away (demo):** the **I'm leaving / I'm back** button at the top of every dashboard page, or `/away` and `/home`.
   Intrusion and removal alerts arm 30 s after a manual away (time to walk out).

Telegram commands: `/status` (cameras, away mode, who's home, battery) · `/snap [camera]` (fresh photo, e.g.
`/snap 2`, `/snap desk`, or all) · `/where <item>` · `/history <item>` · `/sethome` · `/away` · `/home` ·
`/battery` · `/recalibrate` (clear the surfaces first) · `/testalert` · `/help`. Only allowlisted users get
answers. Or just type a question: "where are my keys?", "is my calculator on cam3?", "did I take my wallet?",
"what's on the desk?", "what did I leave behind?".

Dashboard pages: **Home** (core items bar; a card per camera: latest photo, items on it now, which ones it
reminds you about, offline / not-calibrated / camera-moved warnings, Edit panel to rename / pick items /
calibrate, "Refresh photo"; plus a live feed of what happened) · **Items** (one row per item: on which camera
now, or when it was taken; click for every time it was brought in, taken, or left behind) · **History** (grouped by day, filters: items / alerts / home & away / people,
camera, item search; photos open full size; 📲 marks what was pushed to the phone) · **Stats** (on-camera
filtering, frame funnel, Claude and alert latency, Claude calls per hour, trial accuracy, per-camera counters).

## External libraries
**Python** (`requirements.txt`):
- `flask`: web server, `/api/frame` and dashboard.
- `requests`: Telegram Bot API calls for push alerts.
- `python-dotenv`: loads `.env`.
- `paho-mqtt`: MQTT client (camera status / commands, event publishing).
- `numpy`, `opencv-python`, `pillow`: image decoding, crops, pixel diffs, annotated photos.
- `ultralytics`: YOLOv8n, pretrained COCO, no training (person detection + hints).
- `python-telegram-bot`: the Telegram bot (long polling).
- `psutil`: laptop battery / charging (virtual sensor).
- `anthropic`: Claude vision calls with structured JSON output (default LLM provider).
- `openai`: alternative LLM provider (`LLM_PROVIDER=openai`).
- `python-kasa`: optional smart-plug control (`server/plug.py`; not wired into the bot).

**Arduino / ESP32:** ESP32 Arduino core 3.3.x (`esp_camera`, `img_converters` JPEG decode, `WiFi`, `ESPmDNS`,
`HTTPClient`, `Preferences`), **PubSubClient** (MQTT), **ArduinoJson 7**.

**Services / tools:** Mosquitto (MQTT broker), Telegram Bot API, Anthropic API (Claude), SQLite.

## Known limitations
- **Same network:** cameras and server must share a network. At home that's the home Wi-Fi (the phone can
  leave); for the in-class demo it's the phone hotspot, so there the phone can't really leave. The laptop must
  stay home and awake; a real install would use an always-on box (e.g. a Raspberry Pi).
- **Image quality:** the OV3660 frames are low-resolution and washed out, so cameras must sit close to the
  surface; thin objects at the frame edge change < 1% of pixels and are mainly caught by the confirmation look.
- **LLM latency / cost:** ~1.7 s per check, two checks per change (change + confirmation); answers can still be
  wrong on unclear frames.
- **Live location** updates arrive when Telegram sends them, so departure can lag by a minute or more.
- Patrol mode (pan-tilt), free-text Telegram questions and the Kasa lamp are not implemented.

## AI use
Portions of this project's code and documentation were written with assistance from Claude (Anthropic).
Every source file carries an acknowledgment header. All code was reviewed and tested by the team.
