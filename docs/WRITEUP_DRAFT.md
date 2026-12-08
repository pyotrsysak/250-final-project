<!-- Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team. -->
# Did I Forget It? — Write-up draft (EE 250, [Name 1] & [Name 2])

> Draft for the ≤2-page write-up. Numbers marked **TBD** come from `tools/trials.py` / `tools/metrics_report.py`.
> The block diagram must be drawn by hand (checklist at the end).

## Description
A home monitor that tells you what you forgot when you leave. Three ESP32-S3 camera nodes sit just above
the surfaces where things get left behind (desk, nightstand, door tray). When you leave and an object is
still on a watched surface, Telegram sends you a photo: "You left your lighter on the desk!". While you're
away, a watched item disappearing or motion is also pushed. Everything is logged; only what matters is pushed.

## Components & protocols
- **3× ESP32-S3-CAM (OV3660):** capture, on-device change detection, HTTP upload, MQTT status/commands.
- **Laptop server (Python):** Flask on port 8000, YOLOv8n worker, per-camera detection worker, rules engine,
  SQLite, Telegram bot, Mosquitto broker on port 1883, laptop battery as a virtual sensor (psutil).
- **Web dashboard (Flask + plain HTML/JS, polling):** Home (core items; a card per camera: latest photo,
  what's on the surface now, what it reminds you about, rename / pick items / calibrate; live activity feed),
  Items (each item: where it is now or when it was taken, with its brought/taken timeline), History
  (timeline by day with photos and filters), Stats (the numbers below, live). An "I'm leaving" button on every page.
- **Cloud:** Claude vision API, Telegram Bot API. **Phone:** alerts, queries, live location; its hotspot is the demo network.

**HTTP for images, MQTT for control.** A 9–20 KB JPEG sent on change fits a POST with metadata headers
(`X-Cam-Id`, `X-Kind`, counters), acknowledged immediately and processed asynchronously. Commands and 10 s
status heartbeats are small and many-to-one, which suits pub/sub; MQTT's retained status and last-will give
"camera offline" for free. Telegram uses **long polling** (outbound only): no port forwarding needed.

## Processing techniques
1. **On-device change detection.** Each VGA frame is decoded at 1/8 scale to an 80×60 grayscale thumbnail
   and blurred. Change = fraction of pixels with |Δ| > 25, measured against the *previous* thumbnail (motion)
   and a *reference* thumbnail from the last settled scene (slow changes). State machine IDLE → MOTION
   (one `start` frame, then `during` frames ≤ 2 fps) → SETTLING (2 s quiet → one `settled` frame) → IDLE,
   plus one periodic frame every 5 s as a safety net. Ignore masks and thresholds are tunable over MQTT.
2. **Calibration diff + open-vocabulary vision LLM.** Each camera has a calibrated picture of its empty
   surface. A cheap 96×72 brightness-normalized pixel diff against the last checked frame (gate: 1% of pixels)
   decides whether to spend an LLM call. Claude gets BACKGROUND + NOW and returns strict JSON: every object
   in NOW that is not in the background (any object, named with ~50 standard names when they fit). That list
   is the camera's state; `item_added` / `item_removed` are computed in code.
3. **Occlusion handling.** A confident YOLO person box (≥ 0.6) skips the frame; otherwise Claude reports
   `blocked` when a hand or arm covers the surface. Blocked frames never change state or become a baseline.
   Other YOLO labels are passed to Claude only as "often wrong" hints.
4. **Confirmation look.** ~10 s after each change, Claude checks one still frame again even if nothing moved,
   so a wrong first answer (often taken as the hand leaves) is corrected.
5. **Rules engine.** Departure → away mode → wait for workers to go idle → forgotten-item check per camera
   (core items such as wallet / keys / ID on every camera, plus that camera's extras, or "anything new") →
   one alert per camera with its photo, each item once per departure. While away: removal of a watched
   item, motion (intrusion), unplugged/low battery. 30 s grace after a manual away, 5 min cooldown per
   (type, camera, item) for those, offline cameras skipped.
6. **Questions from anywhere.** A Telegram message ("is my calculator on the desk?") goes to Claude text-only,
   which returns {intent, items, camera}. The answer is built from SQLite (current camera states, added /
   removed events). If the log says "not there", the bot snaps that camera over MQTT and asks Claude about
   the fresh photo before answering "no".
7. **Location geofence.** Telegram live-location updates → distance to home minus the fix's GPS accuracy =
   the closest you could be. Leave when that is > 50 m, return when it is ≤ 30 m (hysteresis), crossings only,
   fixes worse than ±100 m ignored, all sharers must be out. A vague fix indoors can't fake a departure, so the
   radius can be small.

## Key design choices
- **Filter on the camera:** most frames never cross the network.
- **Calibrated background, not frame-to-frame diff:** catches any object, and a wrong answer is fixed by the
  next check instead of accumulating.
- **LLM only behind a pixel gate:** the expensive step runs only when the picture changed.
- **Claude decides, YOLO hints:** YOLO's 80 COCO labels mislabeled our frames (pull-up bar → "clock").
- **Departure from phone location:** close-up cameras only ever see a hand, so "no person for 20 s" meant
  "nobody touching the desk".
- **Rules, not the LLM, decide what is important:** alerts are deterministic, testable and rate-limited.
- **Remind once per departure, not per 5 minutes:** a time cooldown silently swallowed a real reminder when
  we left twice within 5 minutes; "already reminded this trip" is what the user actually means.
- **The LLM routes questions, the database answers them:** Claude never invents where an item is; it only
  parses the question. Answers quote logged state and times, and a "no" is checked with a fresh photo.
- **Two worker threads:** 2–3 s LLM calls never delay person detection or the camera's HTTP reply.

## Measured results
| Metric | Result |
|---|---|
| Frames filtered on the camera | static scene: 2 of 166 sent in 30 s (98.8%); overall incl. 5 s heartbeat: cam1 316 / 10,885, cam2 285 / 9,003 sent (~97% never sent) |
| YOLOv8n inference (CPU, M-series Mac) | median 56 ms, p95 73 ms (n = 1,467) |
| Claude check latency | median 1.67 s, p95 3.45 s (n = 170, 0 failures) |
| Claude tokens per check | input median 1,015 (p95 1,752), output median 16 |
| Trigger → Telegram delivered | median 1.80 s, p95 5.52 s (n = 18); live forgotten-item alert 1.3 s after "Set away" |
| Pixel gate calibration (cam 2) | quiet 0.0–0.2%; pen 1.2%; lighter 1.3–3%; cup ~15%; moved camera 54–92% |
| Detection accuracy (item placed / removed) | **TBD (tools/trials.py)** |
| False alerts with no change | **TBD (tools/trials.py)** |
| Time from change to correct state | **TBD (tools/trials.py)** |

## Limitations, causes, remedies
- **Cameras and server must share a network.** Cameras join the home Wi-Fi first and fall back to the phone
  hotspot (in-class demo), so at home the phone can leave; but Wi-Fi passwords are compiled in and the laptop
  must stay home and awake. Remedy (real product): Wi-Fi provisioning (ESP32 captive portal or BLE app); an
  always-on home hub (e.g. Raspberry Pi) found by mDNS; or a cloud server with HTTPS, MQTT over TLS and
  per-device tokens: same protocols, only the address changes. Telegram, Claude and live location already
  work from anywhere.
- **Low-res, washed-out OV3660 images** → cameras sit very close; remedy: diffuse light, matte surface.
- **Thin or edge objects** change < 1–2% of pixels (a lighter sliver: 0.1%), near or below the gate; the
  confirmation look catches some. Remedy: color diff, lower gate, better lighting.
- **LLM cost/latency:** ~2 calls per change, 1–3 s each; occasional wrong answers on unclear frames.
- **Live location cadence** is up to Telegram; departure can lag. Geofence radius trades lag vs false alarms.

## Lessons learned
- **A closed vocabulary hid objects:** a lighter in plain view came back as "nothing" because the JSON schema
  allowed only 20 names. Open names + aliases fixed it.
- **Prompts can prime the model:** telling Claude what it saw last time made it report a removed cup.
- **The sensor must fit the question:** camera-based departure fired while we sat at the desk.
- **State goes stale:** a moved camera kept its old calibration; an unplugged camera's last state caused an
  alert. Now: stale-calibration warning, offline cameras skipped.
- **Compare against a reference, not just the last frame:** slow removals slipped past frame-to-frame diffs.
- **A big pixel difference is ambiguous:** a chess set and a controller on a close-up table changed 59% of the
  pixels, as much as a moved camera. The "camera moved" warning now also needs two Claude answers in a row
  saying the view itself changed.
- **Rate limits must match the user's intent:** a 5-minute alert cooldown hid a forgotten wallet on our
  second departure; reminders are now once per item per departure.

## Block diagram to draw (by hand)
- Boxes: Cam 1 / Cam 2 / Cam 3 (ESP32-S3: capture → change detection); Laptop server containing Flask
  `/api/frame`, YOLO worker, detection worker (pixel gate → Claude), rules engine, SQLite, Mosquitto, Telegram
  bot, dashboard, battery sensor; Claude API; Telegram cloud; phone; browser.
- Arrows: cams → Flask "HTTP POST JPEG (on change + 5 s)"; cams ↔ Mosquitto "MQTT status / commands";
  detection worker ↔ Claude "background + now → JSON objects"; bot ↔ Telegram "long polling, alerts";
  phone → Telegram "live location, commands"; browser ↔ Flask "dashboard polling".
