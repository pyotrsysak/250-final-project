# Project: "Did I Forget It?" - 3-Camera Home Monitor (EE 250 Final Project)

You are helping two USC EE 250 students build their final project **fast**. The deadline is **Monday Dec 7, 2026**. It is Saturday afternoon. Optimize for: a working end-to-end system as early as possible, then layering features. Every hour matters. Prefer simple, robust solutions over clever ones.

---

## 1. What we're building

A home monitoring system that tells you **what you forgot when you leave**, and lets you **check on your home from anywhere**.

- 3 ESP32-S3 camera nodes watch key zones of a room (desk, nightstand, door tray).
- Cameras only send frames when the scene meaningfully changes (on-device change detection).
- A laptop server runs YOLO + a vision LLM to figure out what's in each zone, keeps a log of every state change in SQLite, and runs rules.
- When the user leaves and a "take-with" item (keys, wallet, AirPods, charger...) is still sitting in a zone -> **Telegram alert with a photo**.
- The user can query from anywhere via Telegram: "is my charger on the desk?", `/snap desk`, `/where keys`.
- A web dashboard (required by the course) shows live views, zone states, events, and metrics.

**Philosophy:** log everything, push only what matters. SQLite always updates; Telegram pushes only high-value events (forgotten item on departure, person detected while away, tracked item disappeared), with cooldowns. Everything else is pull/query.

---

## 2. Course requirements (must all be satisfied - keep these in mind)

1. ≥2 physical nodes -> 3× ESP32-S3-CAM + laptop server.
2. Data collection -> camera frames (real sensor) + laptop battery/charging status (virtual sensor via `psutil`).
3. Non-trivial real-time processing (simple thresholding alone does NOT count) -> on-device change detection w/ settle + masks, YOLO, clean-baseline occlusion handling, multi-condition departure/forgotten-item rules, vision LLM.
4. Node-to-node communication -> HTTP (images) + MQTT (commands, status, events).
5. **Simple web front-end** for visualization/control -> Flask dashboard (Telegram alone does not count).
6. Deliverables: source code, README (names, how to run, external libraries), ≤2-page write-up with a hand-made block diagram, ≤4 min video, in-person demo with Q&A.
7. **AI use must be acknowledged in code comments.** Put this header at the top of every source file you write:
   `// Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.` (use `#` for Python)
8. Graders reward "evidence of effort over time": commit to git after every milestone with descriptive messages, and keep `DEVLOG.md` updated (see §11).

---

## 3. Hardware we have

- **3× FORIOT ESP32-S3-CAM** (ESP32-S3-WROOM N16R8: 16MB flash, 8MB octal PSRAM, OV3660 camera, dual USB-C).
- **1× mini pan-tilt kit** (assembled, 2× SG90-class micro servos) -> goes on **cam 1 only**, used for **patrol mode** (cycling saved preset angles). No tracking, no learned control.
- Jumper wires (M-M, M-F, F-F), mini breadboards.
- 1× TP-Link Kasa smart plug (EP10) -> optional lamp control (lowest priority).
- Laptops: macOS (server). USB-C cables + phone chargers for power.

### Camera pinout
Clone ESP32-S3-CAM boards vary. **First try the `CAMERA_MODEL_ESP32S3_EYE` pin map** (same as Freenove ESP32-S3-WROOM CAM) from the Arduino `CameraWebServer` example. If the camera fails to init, stop and ask us for the pinout diagram from the product listing - do not guess repeatedly.
- Arduino board settings: "ESP32S3 Dev Module", **PSRAM: OPI PSRAM**, Flash: 16MB, USB CDC On Boot: Enabled.

### Servo wiring (cam 1)
- Servo red -> breadboard 5V rail; brown -> GND rail; orange (signal) -> a free GPIO each.
- Board 5V and GND -> same rails (**shared ground**).
- Choose signal GPIOs NOT used by the camera, PSRAM (35-37 on octal), USB (19/20), UART (43/44), or strapping pins (0, 3, 45, 46). Candidates: **GPIO 14 and 21** - verify against the board silkscreen before wiring.
- Move one servo at a time; power from a 2A charger to avoid brownouts.

---

## 4. Network

- Everything runs on **one phone hotspot** (2.4 GHz / iPhone "Maximize Compatibility"), both at home and for the in-class demo. USC Wi-Fi will not work with ESP32.
- Cameras find the server via `config.h` (`SERVER_HOST`). Also implement mDNS lookup of the laptop hostname (e.g. `pete-mbp.local`) as the default, with IP fallback, so changing networks doesn't require reflashing.
- **Local Mosquitto broker** on the laptop for camera <-> server MQTT.
- **Telegram bot uses long polling** -> works from anywhere with no port forwarding. (A cloud MQTT broker like HiveMQ is an optional bonus node, only if time allows.)

---

## 5. Architecture & interfaces

```
[Cam1 + pan-tilt (patrol)]  [Cam2 fixed]  [Cam3 fixed]
        |  HTTP POST JPEG (on change)  |  MQTT status/cmd
        v                               v
   [Laptop server: Flask + Mosquitto + YOLOv8n + rules + SQLite]
        |                      |                    |
  [Vision LLM API]      [Telegram bot]       [Web dashboard]
                        (alerts/queries)     (live, zones, events, metrics)
   + psutil laptop battery publisher, + Kasa plug (optional)
```

### HTTP (images - too big for MQTT)
**Server port is 8000** (not 5000 - macOS AirPlay Receiver owns 5000). Server mDNS name: `Ryans-MacBook-Pro-244.local`.
`POST /api/frame` - body: raw JPEG (must start with `FF D8`, else 400). Headers:
- `X-Cam-Id`: `1|2|3`
- `X-Kind`: `start | during | settled | snap | patrol`
- `X-Preset`: preset index (cam 1 patrol only, else omit)
- `X-Seq`: monotonically increasing frame counter
- `X-Captured`, `X-Sent`: cumulative counters since boot for bandwidth metrics (frames captured vs frames sent)
- Server replies `200 {"ok":true,"frame_id":N}` immediately (YOLO runs async), so a short HTTP timeout (~5 s) is fine.

### MQTT topics
- `home/cam/{id}/cmd` <- server: `{"snap":true}`, `{"goto":N}`, `{"patrol":true|false}`, `{"recalibrate":true}`, `{"threshold":0.07}`
  - On `{"snap":true}`: capture and POST **immediately** with `X-Kind: snap` (Telegram `/snap` waits up to 8 s for it). For cam 1 the server sends `{"goto":N}` first, then `{"snap":true}` - finish the move + settle before snapping.
  - Broker: Mosquitto on the server laptop, port 1883, no auth (started by `./run_server.sh`).
- `home/cam/{id}/status` -> cam, every 10s: `{"uptime":..,"rssi":..,"captured":..,"sent":..,"heap":..}`
- `home/events` -> server publishes every logged event as JSON
- `home/laptop/battery` -> `{"pct":80,"charging":true}`
- `home/plug/cmd` <- `{"on":true}` (optional)

### SQLite schema (suggested)
- `cameras(id, name, last_seen, rssi)`
- `zones(id, cam_id, preset, name, x, y, w, h, take_with_items JSON)` - normalized coords 0-1; for cam 1 each patrol preset has its own zones.
- `frames(id, cam_id, preset, ts, kind, path, person_present, yolo_json)`
- `baselines(zone_id, frame_id, ts)` - the **last clean baseline** per zone
- `zone_states(id, zone_id, ts, items JSON, frame_id)`
- `events(id, ts, type, zone_id, item, frame_id, details JSON, notified)`
  types: `item_added, item_removed, person_entered, person_left, departure, forgotten_item, intrusion, battery_low, unplugged`
- `metrics(ts, name, value)`

---

## 6. Core algorithms (this is the technical heart - implement carefully, keep explainable)

### 6.1 On-device change detection (ESP32, C++)
- Capture JPEG (VGA or SVGA). For comparison, decode to a tiny grayscale (~80×60, e.g. via `jpg2rgb565` with 8× scale or equivalent) and blur lightly.
- Compare against previous small frame: fraction of pixels whose abs diff > `PIXEL_DELTA` (~25). If fraction > `CHANGE_FRAC` (~0.05-0.10) -> motion.
- Respect a static **ignore mask** (rectangles, sent via MQTT/config).
- State machine: `IDLE -> MOTION -> SETTLING -> IDLE`
  - On entering MOTION: send one `start` frame.
  - During MOTION: send `during` frames at most **1 fps** (so the server can see people).
  - When diff stays below threshold for **~2 s** -> send one `settled` frame -> IDLE.
- Global rate limit; count captured vs sent frames (bandwidth-saved metric).
- **Fallback (time-box 60 min):** if on-device decode/diff fights us, stream 1 fps to the server and do identical change detection server-side. Keep the same state machine and logging so the design story stays intact. Tell us if you switch.

### 6.2 Patrol (cam 1, C++, `ESP32Servo`)
- Presets stored as `(pan, tilt)` pairs (set via dashboard / MQTT `goto` + "save preset").
- Loop: move to preset -> wait ~1.5 s to settle -> capture -> run change detection against **that preset's** previous frame -> send if changed (or `patrol` heartbeat frame every N cycles) -> next preset.
- Server treats each preset as its own virtual view with its own zones and baselines.

### 6.3 Server detection
- **YOLOv8n** (`ultralytics`, pretrained COCO, **no training**) on every received frame -> person present? + COCO objects (cell phone, laptop, backpack, handbag, bottle, cup, book...). Log inference ms.
- **Small items** (keys, wallet, AirPods case, charger) aren't in COCO -> **vision LLM on zone crops**, only on `settled` frames where a zone changed (cost control). Send **before (baseline) + after crops** and ask for strict JSON: `{"added":[...], "removed":[...], "present":[...]}` restricted to our item vocabulary. Abstract the LLM behind `llm.py` so we can switch providers (Anthropic or OpenAI key in `.env`).

### 6.4 Clean-baseline occlusion handling (important!)
- Each zone keeps a **last clean baseline**: most recent `settled` frame where YOLO found **no person overlapping that zone**.
- Frames with a person overlapping a zone = occluded -> baseline frozen, no item diff for that zone.
- When a `settled` frame arrives with the zone unoccluded -> per-zone pixel diff (crop) vs clean baseline. If changed -> LLM before/after -> log `item_added` / `item_removed` -> update `zone_states` -> this frame becomes new baseline.
- **Never** diff against the most recent (possibly occluded) frame.

### 6.5 Departure / forgotten items / away mode (rules engine)
- **Departure** = person seen in any camera within last `T_PRESENT`, then **no person in any camera for `N` seconds** (default 20 s, configurable) -> log `departure`, auto-enable **away mode**. Also manual `/away` and `/home`.
- On departure: wait for all zones to settle, then for each zone whose current state contains a `take_with` item -> `forgotten_item` event -> Telegram alert with the zone crop: "You left your **keys** on the **door tray** ".
- In away mode: person detected -> `intrusion` alert with photo.
- Tracked item removed while away -> alert.
- Laptop: unplugged/low battery while away -> alert.
- **Cooldown**: same (type, zone, item) at most once per 5 min. Log every alert's departure->sent latency.

---

## 7. Telegram bot (`python-telegram-bot`, long polling)
- Allowlist both partners' chat IDs (`.env`). Ignore everyone else.
- Commands: `/status` (cams online, away mode, battery), `/snap <zone|cam>` (sends MQTT snap / patrol `goto`, waits for frame, replies with photo), `/where <item>` (latest zone_state containing it + photo), `/history <item>` (last N events), `/away`, `/home`, `/battery`, `/lamp on|off` (optional), `/recalibrate`.
- Free text (e.g. "is my charger on the desk?") -> LLM with recent zone_states + latest relevant crop -> short answer + photo.

## 8. Web dashboard (Flask + plain HTML/JS, no heavy framework)
- **Live**: latest frame per camera/preset with zone boxes + person boxes overlaid; status (online, RSSI, last seen).
- **Zones editor**: draw/save zone rectangles on the latest frame; mark take-with items per zone; save patrol presets (nudge pan/tilt buttons -> save). Recalibrate button (reset baselines).
- **Events timeline** with thumbnails, filter by type/item.
- **Metrics**: bandwidth saved (sent/captured), YOLO ms, alert latency, LLM calls, per-camera frame rates.
- Auto-refresh via polling or SSE. Clean, readable - this is shown in the video and demo.

---

## 9. Repo structure
```
/firmware/cam_node/          # Arduino sketch: camera, wifi, mDNS, change detection, HTTP, MQTT
   cam_node.ino, config.h (CAM_ID, WIFI, SERVER_HOST, PATROL=0/1), camera_pins.h
/server/
   app.py            # Flask: /api/frame + dashboard routes
   detect.py         # YOLO wrapper
   zones.py          # zone crops, baselines, occlusion logic
   rules.py          # departure, forgotten items, away mode, cooldowns
   llm.py            # vision LLM abstraction
   bot.py            # Telegram bot
   mqtt_bridge.py    # Mosquitto client
   battery.py        # psutil publisher
   plug.py           # Kasa (optional)
   db.py, schema.sql
   templates/, static/
/tools/
   fake_cam.py       # simulates a camera node from laptop webcam or image folder (same HTTP/MQTT protocol)
   trials.py         # logs labeled trial runs for accuracy measurements
   metrics_report.py # prints numbers for the write-up
README.md  DEVLOG.md  .env.example  .gitignore  requirements.txt
```
Secrets only in `.env` (gitignored).

---

## 10. Build order (milestones - do them in this order, verify each before moving on)

**M0 - Scaffold (30 min):** repo, requirements, `.env.example`, schema, Flask stub, Mosquitto running, `fake_cam.py` posting webcam frames using the real protocol. *Lets server work start before hardware works.*
**M1 - One real camera end-to-end (top priority):** flash cam 2 with a minimal sketch (camera init + Wi-Fi + POST every 2 s). Frame shows up in Flask and is saved. before anything else.
**M2 - Detection loop:** YOLO on incoming frames, frames + detections in SQLite, basic dashboard live view.
**M3 - Telegram vertical slice:** `/snap` and a test alert work from a phone on cellular.
**M4 - On-device change detection** (state machine, start/during/settled, counters). Flash all 3 cams.
**M5 - Zones + clean baselines + LLM item diff.** Zones editor on dashboard.
**M6 - Rules:** departure, forgotten-item alert, away mode, intrusion, cooldowns. **<- core feature complete. Commit + tag `v-core`.**
**M7 - Patrol on cam 1** (servos, presets, per-preset zones).
**M8 - Polish:** dashboard metrics/timeline, battery, free-text Telegram queries, Kasa plug (last).
**M9 - Measurement + docs:** `trials.py` run (~30 labeled trials: item left/taken, person in/out), metrics report, README, write-up support (§12).

If behind schedule, cut from the bottom: Kasa plug -> battery -> free-text queries -> patrol -> dashboard polish. **Never** cut M1-M6.

---

## 11. How to work with us
- We're two people working in parallel: **Partner A = firmware/hardware**, **Partner B = server/bot/dashboard**. Keep the protocol (§5) stable so both halves connect on the first try; if you must change it, say so loudly and update both sides.
- Small steps. After each change, tell us exactly how to run/test it (commands, expected output).
- Time-box hardware problems (~45 min), then propose a fallback.
- Don't over-engineer: no Docker, no ORMs, no frontend frameworks, no auth beyond the Telegram allowlist.
- Make thresholds/timings configurable (config file or MQTT) - we'll tune them live.
- Log generously with timestamps (helps debugging and the metrics).
- Commit after each milestone with a clear message (e.g. `M4: on-device change detection with settle state machine`).
- Maintain `DEVLOG.md`: date/time, what we did, what broke, how we fixed it, decisions + why. This becomes our write-up's reflection/limitations section.
- Explain design choices briefly as you go - we must be able to defend every choice in the live Q&A.

---

## 12. Docs & demo support (M9)
- **README.md**: team names (placeholders), system overview, hardware list, wiring, setup (Arduino board settings, libraries, Python venv, Mosquitto, `.env`), how to run each component, external libraries list, AI-use acknowledgment.
- **Write-up support**: a concise draft of description, components/protocols, processing techniques, design choices (HTTP vs MQTT, on-device filtering, clean-baseline occlusion, rules vs LLM for importance, Telegram long polling), measured results, limitations + causes + remedies, lessons learned. We will make the block diagram ourselves (must be hand-made, not LLM text).
- **Demo resilience**: works on phone hotspot; mDNS server discovery; quick zone recalibration for the tabletop demo rig; a `--seed-demo` option to preload a few real events so the dashboard isn't empty; clear startup script (`./run_all.sh`).

---

## Start now
1. Ask us at most 3 quick questions only if truly blocking (e.g. laptop hostname, which LLM provider key we have).
2. Then do **M0**, and give Partner A the exact steps for **M1** (Arduino IDE setup, board settings, minimal camera sketch) so both of us are working within 15 minutes.
