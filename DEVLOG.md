# Dev Log - "Did I Forget It?"

Entries tagged by who did the work: [firmware] = Partner A, [server] = Partner B.

## [firmware] 2026-12-05 (Sat) ~14:30 - M0 scaffold + M1 firmware

**Did**
- Repo scaffold: `.gitignore`, `.env.example`, `requirements.txt`, `server/schema.sql`, `server/db.py`.
- `server/app.py`: Flask `POST /api/frame` (raw JPEG + `X-Cam-Id/X-Kind/X-Preset/X-Seq/X-Captured/X-Sent`),
  saves to `data/frames/cam{id}/`, logs to SQLite `frames`, updates `cameras.last_seen`. Minimal live dashboard at `/`.
- `tools/fake_cam.py`: simulated node (webcam or image folder) using the exact firmware protocol.
  `--mode change` implements the same IDLE->MOTION->SETTLING state machine planned for the ESP32 (M4).
- `firmware/cam_node/`: M1 sketch - camera init (ESP32S3_EYE pin map), Wi-Fi, mDNS server lookup with IP
  fallback, POST every 2 s with protocol headers.
- `server/mosquitto.conf` for M4 MQTT.

**Verified**: on Windows dev box, fake_cam -> server -> SQLite -> `/api/cameras`, `/api/latest/2.jpg`, dashboard all 200;
non-JPEG body correctly rejected with 400.

**Decisions**
- Server port **8000**, not Flask's default 5000: macOS AirPlay Receiver occupies 5000 -> ESP32 would get 403s.
- Mosquitto 2.x listens on localhost only by default -> custom conf with `listener 1883 0.0.0.0`.
- `config.h` is gitignored (Wi-Fi password); `config.example.h` is committed.
- Camera at VGA / JPEG q12, `CAMERA_GRAB_LATEST` so every capture is fresh, PSRAM frame buffers.
- One SQLite connection per call + WAL mode -> safe across Flask/MQTT/bot threads with no ORM.

## [server] M0 - Scaffold (Dec 5, 2026)

**What:** Created server-dev branch with full project scaffold: Flask app with `/api/frame` endpoint, SQLite schema, YOLO/LLM/bot/MQTT stubs, fake_cam.py for testing without hardware, minimal web dashboard.

**Decisions:**
- HTTP for images (too large for MQTT), MQTT for commands/status (lightweight pub/sub).
- SQLite for simplicity - no ORM, just raw SQL via a thin db.py helper.
- fake_cam.py posts webcam frames using the same protocol as real ESP32 cameras, so server development doesn't block on firmware.
- All thresholds/timings configurable via constants at top of files.

**Status:** Flask serves frames, fake_cam posts to /api/frame, frames saved to disk + SQLite, dashboard shows latest frame per camera.

## [firmware] 2026-12-05 (Sat) - first flash (cam 2)

- Arduino ESP32 core **3.3.13** (not 4.0.0: brand-new major, same risk that made us skip ESP-IDF 6.0 for
  the camera driver). Sketch compiles: 1.1 MB / 3 MB app partition.
- Flash attempt 1 failed (`Invalid head of packet 0x1B`): old firmware's serial logs blocked auto-reset.
  Fix: hold BOOT, tap RST, release BOOT -> board enumerates on its native USB port (COM7), upload OK.
  After upload, tap RST once to leave download mode.
- **Pin map confirmed**: `Camera OK. Sensor PID=0x3660`, PSRAM = 8 MB detected. ESP32S3_EYE map works on the FORIOT board.

## [server] M2 - Detection loop (Dec 5, 2026, ~3 PM)

**What:** YOLOv8n (pretrained COCO, CPU) runs on every incoming frame. Results (`person_present`, boxes, inference ms) go into `frames.yolo_json`; `yolo_ms` and `pipeline_lag_ms` go into `metrics`. Live dashboard polls `/api/live` every 1 s and draws person/object boxes + zone rectangles as an SVG overlay. Camera `captured`/`sent` counters (from HTTP headers and MQTT status) are stored per camera -> "bandwidth saved" on the dashboard.

**Decisions:**
- **YOLO runs in one background worker thread (`server/pipeline.py`), not in the HTTP handler.** The ESP32's POST returns in a few ms instead of waiting ~40 ms+ for inference, so cameras never stall. One worker = no 3× parallel inference fighting over the CPU, and frames are processed in arrival order (matters for baselines in M5).
- **Backpressure:** if ≥4 frames are queued, `during` frames skip YOLO. `start`/`settled`/`snap`/`patrol` are always processed because zone + rules logic needs them.
- `pipeline.wait_for_frame(cam, after_ts)` lets the Telegram `/snap` command (M3) block until the requested photo arrives and is processed.
- Measured: YOLOv8n ≈ 33-45 ms/frame on CPU (M-series MacBook), ~3.6 s one-time warmup at startup.

**What broke / fixes:**
- Port 5000 is owned by macOS AirPlay Receiver (ControlCenter) -> **server now runs on port 8000.** Firmware `config.h` must use 8000.
- `brew services start mosquitto` failed: Homebrew ships no config file. Added `server/mosquitto.conf` (listener on 0.0.0.0:1883, anonymous - Mosquitto 2.x only listens on localhost by default, so ESP32s couldn't connect). `run_server.sh` starts it.
- `tools/fake_cam.py` from M0 had a `SyntaxError` (`global` after use) - fixed.

## [server] M3 - Telegram vertical slice (Dec 5, 2026, ~3 PM)

**What:** Bot with `/snap [cam|zone]`, `/status`, `/where`, `/history`, `/away`, `/home`, `/battery`, `/recalibrate`, `/testalert`, `/help`. Push alerts go through a new `server/notify.py`. `fake_cam.py` now subscribes to `home/cam/{id}/cmd` and answers `{"snap":true}` like the real firmware will.

**How `/snap` works:** bot publishes `{"snap":true}` (plus `{"goto":N}` first for a cam-1 patrol zone) -> camera POSTs a `snap` frame -> YOLO worker processes it -> `pipeline.wait_for_frame()` wakes the bot -> reply with the photo, YOLO boxes + zones drawn on it (or cropped to the zone for `/snap desk`). If the camera doesn't answer in 8 s, the bot replies with the latest stored frame and says how old it is.

**Decisions:**
- **Long polling** (bot makes outbound requests to Telegram) -> works on the phone hotspot / any network, no port forwarding or public IP.
- **Push alerts are separate from the bot.** `notify.send_alert()` uses Telegram's plain HTTPS Bot API from its own sender thread, so the rules engine / YOLO worker can fire alerts from any thread without touching the bot's asyncio loop, and a slow upload never blocks processing. It records `alert_latency_ms` and marks `events.notified`.
- **Allowlist:** only IDs in `TELEGRAM_ALLOWED_IDS` get answers; anyone else is ignored but their ID is logged - which is also how we find our own IDs.
- Bot handlers wrapped so one exception replies "Something broke" instead of killing the bot.

**Measured:** `/snap` end-to-end with fake_cam on localhost ≈ 0.08 s (MQTT -> POST -> YOLO -> photo ready). Real cameras will add Wi-Fi + capture time.

**What broke / fixes:**
- python-telegram-bot's `run_polling()` in a background thread needs its own event loop and `stop_signals=None` (signal handlers only work in the main thread).
- First `/snap` test timed out because Mosquitto wasn't running - the 8 s fallback kicked in as designed.
- **Security fix:** `httpx` (inside python-telegram-bot) logs every request URL at INFO, and Telegram URLs contain the bot token -> the token was printed in the server log. Set the `httpx` logger to WARNING in `app.py`.
- **Live test from phone on cellular (3:45 PM):** `/snap 2` -> MQTT snap -> fake cam POSTed a `snap` frame within the same second -> photo back on phone; whole command incl. Telegram upload ≈ 2.5 s. `/testalert` push delivered in ≈ 1.6 s. Allowlist confirmed: messages from an unlisted ID were ignored and logged.

## [firmware] 2026-12-05 (Sat) ~15:30 - M1: real camera end-to-end

- Cam 2 -> home Wi-Fi (2.4 GHz) -> Flask server on the Windows dev laptop (192.168.1.201:8000).
- **mDNS worked against Windows** (`Pyotr-Laptop.local` resolved), so the IP fallback wasn't needed.
- VGA JPEG q12 ≈ 9.7 KB/frame; POST latency 265-740 ms (RSSI −43 dBm). Frames saved + logged in SQLite, image looks correct
  (vflip fix for OV3660 is right).
- Windows treats home Wi-Fi as a *Public* network -> inbound port 8000 needed a firewall allow.
- Tooling note: `arduino-cli monitor` printed nothing when piped; reading COM7 with pyserial (DTR/RTS low) works.

## [both] Merge firmware (main) + server (server-dev) - Dec 5, 2026, ~4 PM

- Both partners had independently scaffolded `server/` + `tools/fake_cam.py` at M0 (firmware side needed a stub server to test M1).
  On merge we kept the server-dev server (already at M3: YOLO worker, dashboard, Telegram bot) and the firmware from main.
- `tools/fake_cam.py` merged: firmware side's `--mode change` (same IDLE->MOTION->SETTLING state machine as M4 firmware)
  + server side's MQTT `snap` handling, 10 s status heartbeat and `--test-pattern`. Accepts both `--cam` and `--cam-id`.
- Protocol check: firmware already posts to port **8000** with exactly the §5 headers -> compatible with no changes.
- Combined `.gitignore` (adds `firmware/cam_node/config.h`, WAL files), `requirements.txt`, `.env.example` (+ rules timings).

## [server] M5 - Zones, clean baselines, LLM item diff (Dec 5, 2026, ~4 PM)

**What:** Zones editor (`/zones`: drag a rectangle on a camera's latest frame, name it, tick take-with items; edit/delete/recalibrate), and the item-tracking pipeline in `server/zones.py`. Vision LLM (`server/llm.py`) tells us which personal items were added/removed. Events (`item_added`/`item_removed`) are stored in SQLite and published on MQTT `home/events`. Live view labels each zone with what's in it.

**How a settled frame flows:** YOLO worker -> zones worker. Per zone:
1. Person box overlaps zone -> **occluded**, skip; baseline frozen.
2. No baseline yet -> this clean frame becomes the baseline; LLM takes a first inventory.
3. Pixel diff of zone crop vs **clean baseline** (64×64 gray, blur, *mean-brightness subtracted*, |Δ| > 25 on > 3% of pixels).
   - Unchanged -> baseline refreshed (follows slow lighting drift). No LLM call.
   - Changed -> LLM gets BEFORE + AFTER crops -> events, new zone state, new baseline. If the LLM call fails nothing is updated, so the next settled frame retries against the same clean baseline.

**Decisions:**
- **Zones run on their own worker thread**, separate from YOLO: LLM calls take 2.5-6 s and must not delay person detection on the frames behind them. One worker -> zone updates stay in frame order.
- **LLM only on change** (pixel diff gate): measured ~1¢ per comparison (≈1.0-1.4k input tokens, 26-160 output). An unchanged settled frame costs nothing.
- **Model:** `claude-opus-5-5` at low effort (simple visual comparison -> fast/cheap), configurable via `LLM_MODEL` / `LLM_EFFORT` in `.env`. **Structured outputs** with an `enum` of our item vocabulary -> the API guarantees valid JSON and no invented item names. Server-side refusal fallback enabled (Anthropic's default recommendation for this model).
- **Brightness normalization** in the diff so lamps / auto-exposure don't trigger LLM calls.
- `DB_PATH` configurable in `.env` (lets us run a throwaway test server with a scratch DB).

**Tests:**
- Scripted scenario through the real `/api/frame` + YOLO + zones worker (LLM mocked to count calls): first frame -> inventory; same scene -> no call; **25% brighter -> diff 0.000, no call**; `during` frame ignored; **person over zone -> occluded, baseline frozen**; item placed -> 1 call -> `item_added keys`; unchanged -> no call; item removed -> 1 call -> `item_removed keys`.
- Real Claude, real browser: drew a "desk" zone in the editor, posted a desk frame then one with a phone in it -> diff 0.070 -> `item_added phone @ desk` in 2.5 s; YOLO independently boxed "cell phone 0.62".

## [server] M6 - Rules: departure, forgotten items, away mode, intrusion, cooldowns (Dec 5, 2026, ~4:15 PM)

**What:** `server/rules.py`, wired into the YOLO pipeline (every frame), the zones worker (item removals), Telegram (`/away`, `/home`, `/status`) and the dashboard (presence pill + "Set away / I'm home" button, `POST /api/away`).

**Departure is NOT "no person for 20 s".** Cameras only send frames when something moves, so someone sitting still produces *no frames*, and a plain timer would call that a departure. Instead we keep each camera's **latest view** (did its last processed frame contain a person?). The house is empty only when **every online camera's latest view is person-free**, and departure fires once that has held for `DEPARTURE_SECONDS` (20). Sitting still -> your latest view still shows you -> no departure. Cameras that stop sending heartbeats (offline) are ignored rather than trusted forever. With no camera online we never guess a departure.

State machine: `(empty) -> PRESENT` (person seen) `-> CLEARING` (all views clear) `-> AWAY` (20 s), `CLEARING -> PRESENT` if anyone reappears, `AWAY -> /home` re-arms.

**On departure:** log `departure`, enable away mode, then **wait for the pipeline + zones workers to go idle** (the LLM may still be diffing the frame you left in) and for no camera to be mid-motion, max 30 s, then for each zone whose latest state contains a take-with item -> `forgotten_item` events + **one** Telegram alert per zone with the zone crop ("You left your phone on the desk!").

**While away:** person (YOLO conf ≥ 0.5) -> `intrusion` alert with the annotated frame; tracked item removed -> alert; laptop unplugged / battery ≤ 20% (psutil, the virtual sensor) -> alert. After a *manual* `/away` these are armed only after a 30 s grace period (`MANUAL_AWAY_GRACE_S`), so the camera seeing you walk out isn't an "intruder". Auto-departure needs no grace, since every camera was already empty for 20 s.

**Cooldowns:** same (type, zone/camera, item) at most once per 5 min (`ALERT_COOLDOWN_SECONDS`). Every alert records departure->delivered latency (`alert_latency_ms`). One alert can cover several events (`notify` marks a list of event ids `notified=1`).

**Works with today's firmware:** the M1 sketch posts a `snap` every 2 s. Rules use every processed frame, so presence/departure/intrusion already work. Item tracking still needs M4's `settled` frames.

**Tests:**
- Scripted harness (temp DB, departure 2 s, Telegram mocked): **45/45 checks pass**: no departure before anyone seen; sitting still -> none; cam2 empty but cam3 still sees you -> none; cam3 goes offline -> departure in 2.0-2.5 s; forgotten phone (take-with) alerted, book (not take-with) not; low-confidence person -> no intrusion; intrusion cooldown per camera; removal from a pre-departure frame ignored; `/home` re-arms; all cams offline -> no departure; **departure waits while a zone diff is still running, then alerts**; forgotten-item cooldown; manual-away grace; unplugged / low battery; list event ids marked notified; `/api/away` + `/api/live`.
- **Live, real server + real YOLO + real Claude + real Telegram to a phone:** desk zone (take-with keys/wallet/phone) -> Claude inventory `["phone"]` -> person frame (present) -> empty desk -> **departure after 20.9 s** of empty frames -> "You left your phone on the desk!" **delivered 1.16 s after departure** -> person frame while away -> intrusion alert (conf 0.84) delivered in 2.2 s -> dashboard "I'm home" button toggles back.

## [firmware] 2026-12-05 (Sat) ~16:10 - M4: on-device change detection + MQTT (cam 2)

**Did**
- Firmware: each VGA JPEG is decoded at 1/8 scale (`jpg2rgb565_bounded`, JPG_SCALE_8X) -> 80×60 gray -> 3×3 box blur ->
  fraction of unmasked pixels with |Δ| > `pixel_delta` vs the previous thumbnail. State machine IDLE->MOTION->SETTLING->IDLE
  sends `start`, `during` (≤1 fps), `settled` (after 2 s quiet). First frame after boot / recalibrate is sent as `settled`
  so the server always has a baseline.
- MQTT (PubSubClient): retained status every 10 s with Last Will `{"online":false}`; commands `snap`, `recalibrate`,
  `threshold`, `pixel_delta`, `settle_ms`, `mask`, `reboot`. Tunables + mask persist in NVS.
- (A firmware-side `mqtt_bridge.py` + dashboard buttons were written for testing; on merge with M6 we kept the server
  partner's versions, which already covered the same protocol.)

**Verified**: static scene -> 2 frames sent out of 166 captured in 30 s (98.8% saved). MQTT `snap` -> frame at server
in < 2 s, both via `mosquitto_pub` and the dashboard button.

**Broke / fixed**
- RGB565 byte order from the new esp_jpeg-based decoder wasn't documented -> firmware auto-detects it on the first frame
  (correct order gives a far smoother image; wrong order scrambles green bits).
- Commands silently vanished: the winget Mosquitto installer also starts a **Windows service** bound to 127.0.0.1/::1:1883,
  so `mosquitto_pub` (localhost) talked to the service, not our LAN broker. Fix: stop/disable the service; publish via LAN IP.

## [both] Integration on the phone hotspot + YOLO demoted to a hint (Dec 5, 2026, ~5:50 PM)

**Integration:** Mac server on the iPhone hotspot (172.20.10.3, mDNS `Ryans-MacBook-Pro-244.local` resolves; macOS firewall off). All 3 cams flashed with M4 firmware and online; they reconnect by themselves after a server/broker restart (MQTT retry every 5 s). On-device filtering so far: cam1 sent 7 of 5072 captured frames, cam2 19/3466, cam3 6/4159 (>99% never leave the camera).

**What broke and why:**
- "It's not detecting anything": first frames were taken while handling the cams (faces filling the frame, ceilings). YOLO found a person in 2 of ~60 such frames. No zone was drawn, so the LLM never ran. Claude given the same frame's desk crop answered `["phone"]` in 4 s.
- YOLO's object labels were wrong on our frames: pull-up bar -> "clock 0.42", person -> "cat", wall -> "tv 0.64". YOLO can only answer with one of its 80 COCO labels, so anything it doesn't know becomes the nearest wrong one.
- All frames are washed out (contrast std 10-30 vs ~50+ for a normal photo); check lenses for a protective film.

**Decision: YOLO is a hint, Claude is the authority.**
- `detect.py` splits YOLO output: `detections` = person boxes only (drawn on dashboard/Telegram, used by rules); `hints` = every other class, never shown, only passed to the LLM.
- Zones: a *confident* person (≥ 0.6) over a zone still skips it (no LLM call, saves money). Weaker YOLO guesses inside a zone go into the LLM prompt as "often wrong, grain of salt" hints. The LLM now also returns `blocked` (hand/arm/body covering the zone) -> frame ignored, clean baseline kept. First inventory is only taken from an unblocked frame.
- Intrusion = **any motion** (camera sends start/during) while away, not "YOLO saw a person". YOLO only changes the wording ("Person detected" vs "Motion"). Departure for the demo = `/away` or the dashboard button (runs the forgotten-item check); auto-departure stays for cameras that can see people.
- Dashboard caption: "Zone items" (what Claude found per zone) instead of YOLO's object list.

**Tests (real Claude):** hand pasted over the phone -> `blocked: true`; unchanged scene + bogus hints "clock, toilet" -> `present: [phone]`, nothing added; empty shelf + misleading hint "cell phone 0.41" -> `present: []`. Rules harness updated for motion-based intrusion: all checks pass (incl. motion while YOLO skipped a frame for backlog).

## [both] Whole frame = the zone; slow removals missed by the camera (Dec 5, 2026, ~6 PM)

**Zones dropped from the UI.** The OV3660 image is poor, so each camera has to sit right next to what it watches; the whole frame is the area of interest. Every camera (and each future patrol preset) now gets one full-frame zone, auto-created. The drawing editor became a **Setup** page: per camera, a name ("desk") used in alerts, take-with items, recalibrate. Full-frame zones aren't drawn as boxes on the dashboard/Telegram photos. Zone logic itself is unchanged (still supports sub-zones).

**Bug found live: taking an item out produced no frame.** Lighter placed in view -> `start` ... hand held still 2 s -> `settled` frame *with the hand in it* -> hand + lighter removed smoothly -> **nothing sent** (cam online, no more frames). Cause: on-device detection compares each frame only with the *previous* frame. At several captures per second a slow, smooth movement changes < 7% of pixels between any two neighbouring frames, so it never counts as motion.

**Fix (firmware):**
1. Also compare against a **reference** thumbnail (the scene at the last settled frame). In IDLE, "moving" = big change vs the previous frame **or** vs the reference, so a slow change still trips it.
2. **Periodic frame every 5 s** while idle, even with no change: the server always has a recent picture, and its zone diff (vs the clean baseline) catches anything the camera-side check missed.
3. `during` frames at up to 2/s while moving (was 1/s).

## [server] "There's a lighter in frame and it says nothing" (Dec 5, 2026, ~6:40 PM)

- **Cause: closed vocabulary.** Claude's structured output was an enum of 20 items; "lighter" wasn't one, so a lighter in plain view could only come back as `present: []`. The model wasn't the problem (it isn't YOLO's job anymore either).
- **Fix: open vocabulary.** Claude names any portable item (short, generic, lowercase), using our standard names when they fit (list grew to 30: + lighter, vape, lip balm, earbuds, remote, mug, cup, tablet, hat, cards) and reusing names already recorded for that camera. A small alias map keeps names consistent ("car keys"/"key" -> keys, "iPhone" -> phone, "AirPods" -> airpods case). Setup page chips = standard names + anything Claude has seen there. Test on the real frame: `['lighter']`, paper towel correctly ignored.
- **Baseline creep (same class of bug as the firmware one):** every "unchanged" frame used to replace the baseline, so a change slower than 3% per frame could sneak in unseen. Now the baseline only moves after the LLM has looked.
- **Cost leak:** with a frame every 5 s, a view the LLM calls "blocked" (hand resting on the desk, camera pointed at the ceiling) cost one call per frame (~12/min). Now: same picture as the last blocked/failed call -> don't ask again for 60 s (`ZONE_LLM_RETRY_S`). Verified live: one call, then skipped.

## [server] Calibrate on the empty background, flag anything new (Dec 5, 2026, ~7 PM)

**Request:** any object a college student might leave on a desk (pens, pencils, anything) should count, even if it isn't on our list. Calibrate each camera on the empty surface and flag whatever wasn't there.

**Design change: from "diff vs last frame" to "diff vs calibrated background".**
- Each zone stores `calib_frame_id`: the cleared surface, captured with **Calibrate** on the Setup page (the next still frame after you press it). After a restart with no calibration, the first clean frame becomes the background. A frame Claude calls `blocked` (a hand in the way) is never used as the background.
- Cheap gate first: 96×72 grayscale pixel diff against the last frame the LLM checked. Measured on cam 2: quiet frames 0.000-0.002 changed, lighter removal 0.03, so the threshold drops from 3% to **1%**. Below it, no LLM call.
- Above it, one question: *"Image 1 = BACKGROUND, image 2 = NOW: list every object in NOW that isn't part of the background."* The answer **is** the zone's state. `item_added` / `item_removed` are computed in code by comparing it with the previous answer. This makes the result stateless and self-correcting: one wrong answer is fixed by the next call instead of accumulating as a phantom "removed" item.
- Naming stays open ("any loose object someone could pick up, not furniture or the surface"). Standard names grew to 53 with college-desk items (pen, pencil, highlighter, marker, eraser, notebook, textbook, paper, sticky notes, folder, binder, stapler, scissors, tape, ruler, usb drive, cable, mouse, calculator, can, snack, hand sanitizer, tissues...) plus aliases ("pens" -> pen, "post-its" -> sticky notes).
- **New take-with option "anything new"** (now the default; existing zones were migrated to it): on departure, *every* object on the surface that wasn't in the calibration triggers the forgotten-item alert ("You left your lighter and pen on the desk!"). Specific items (keys, wallet...) still work for zones where you only care about some things.

**Tests:**
- Real Claude, cam 2 frames: background = empty, now = lighter -> `['lighter']`; empty vs empty -> `[]`; background with lighter vs now empty -> `[]` (things in the background are never "new").
- **Live bug, fixed:** first calibration attempt on all 3 cams came back `blocked`. cam 2 sits a few cm above the desk with a paper towel filling a corner; the blocked rule said "hand, arm, body *or other large object*", and this close up every object is large. Now only part of a person counts as blocked; everything else is background or a new object. Same frame then: `blocked: false`.
- Rules: harness all pass. New check: `anything` zone with [lighter, pen] -> one alert naming both; zone with take-with [keys] and only a pen -> no alert; cooldown holds.

## [server] Departure from phone location instead of cameras (Dec 5, 2026, ~7:05 PM)

**What happened live:** right after we put a lighter under cam 2, the system decided we'd left the house: departure, a Telegram "you left your lighter" alert, then away mode and intrusion alerts while we were still sitting there handling the cameras. Cause: camera-based departure = "a person was seen, then no person on any camera for 20 s". Our cameras sit a few cm from the surfaces they watch, so the only "person" they ever see is a hand reaching in, and "no person for 20 s" just meant "nobody's touching the desk".

**Decision: departure comes from the phone's location** (`server/location.py`), not the cameras.
- Each of us shares Telegram **Live Location** with the bot once ("until I turn it off"). Telegram delivers the position updates to the bot over the same long-polling connection, as edits of the location message. No extra app, no port forwarding, works from anywhere.
- `/sethome` + "send current location" stores the home point (local SQLite `settings` table).
- Geofence with **hysteresis**: leaving = > 150 m from home, coming back = < 100 m, so GPS jitter at the boundary can't flap away/home. Fixes vaguer than ±100 m are ignored.
- Only **crossings** act: a fix at home while in manual away mode (demo) doesn't cancel it.
- Two people: departure when everyone who is live-sharing is outside; anyone coming back = arrival. Someone whose live share expired doesn't block departure.
- Leaving -> `departure` event `{"reason": "location", "who", "distance_m"}` -> away mode -> forgotten-item check -> Telegram alert. Coming back -> away mode off automatically.
- Camera-based departure is still in the code but **off by default** (`AUTO_DEPARTURE_CAMERAS=0`). `/away`, `/home` and the dashboard button stay as manual overrides.
- Privacy: only the home point is stored; fixes are kept in memory as a distance and never logged as coordinates.

**Limitation (important): the phone is our Wi-Fi.** Everything runs on the iPhone hotspot, so when the phone leaves, the cameras and the laptop lose the network too, and the alert can't be sent. For real use the system needs home Wi-Fi (the cameras just need 2.4 GHz). For the in-class demo, we "leave" by sending the bot a dropped pin somewhere > 150 m away (-> Location -> move the map -> Send Selected Location); a pin back at home = arrival.

**Tests:** geofence harness, all pass: no home -> asks for /sethome; 140 m still home; ±500 m fix ignored; 400 m -> departure + away; 120 m on the way back still away (hysteresis); 60 m -> arrival; manual away not cancelled by a home fix; two people (one home -> no departure; both out -> departure; expired share doesn't block). Rules harness (with camera departure turned on) and the "anything" check still pass.

## [server] Phantom cup, stale calibration, readable Events page (Dec 6, 2026, ~1:50 PM)

**Bug (live): took the cup out, dashboard still said "cup, lighter, spoon".** Two causes, both fixed:
1. **The prompt primed Claude.** It said "objects reported last time: cup, lighter, spoon; if still there, use the same name". On the cup-less frame Claude answered `cup, lighter, spoon` with that line and `lighter, spoon` without it (same images, reproduced). Reworded: the list is "for naming only, NOT a hint about what is there now; objects are often taken away, never list something you can't see". Same frames: cup-less -> `lighter, spoon` (2/2), with cup -> `cup, lighter, spoon`.
2. **One wrong answer stuck forever.** The pixel gate only re-asks Claude when the picture changes, and the checked frame becomes the new reference. Nothing moved after the wrong answer, so it was never re-checked. Now each change gets **one confirmation look ~10 s later on a still frame** (`ZONE_CONFIRM_S`), even if nothing moved: +1 LLM call per change, and a wrong first answer (often taken just as the hand leaves) gets corrected. Tested with scripted answers: wrong answer -> corrected on the confirmation look, item_removed logged, then no further calls while quiet.

**Stale calibration.** cam 2 was moved overnight; its background was still yesterday's view (54% of pixels different), and the Setup page said "Calibrated". Each frame is now also diffed against the calibration (cached, cheap); ≥ 40% different (`ZONE_STALE_CALIB_FRAC`; measured: moved camera 54-92%, a cup ~15%) -> Setup page shows "the picture is 54% different from the calibration. If the camera moved: clear the surface, then Calibrate" and the log warns once.

**Removal alerts only for watched items.** While away, every removed item used to push an alert (a cup too). Now only items ticked on the Setup page (or any item if "anything new" is ticked) push; everything is still logged.

**Events page rewritten:** local date + time, readable labels (Added / Removed / Left home / Back home / Intrusion...), where it happened by camera name (never "zone 3"), a thumbnail of the frame, if it was pushed to Telegram, filter by type and item, auto-refresh. "Zone" wording removed from Telegram replies and the dashboard too: from the user's point of view a camera *is* the area it watches.

**Also caught by the harness before it went live:** the calibration-cache code used `calib["id"]`, but the row's key is `frame_id`: the zone worker would have crashed on every frame.

## [both] Full away-mode test passed live (Dec 6, 2026, ~2:05 PM)

cam 2 watching only the lighter (cup and spoon also on the desk):
- **Set away** at 14:02:34 -> "You left your lighter on the cam2!" delivered to Telegram in 1.3 s.
- Lighter pushed to the edge of the frame: Claude kept reporting it, correctly (a sliver was still visible).
- Lighter picked up -> "Lighter was removed from the cam2 while you're away" delivered. Notable: that removal changed only **0.1%** of pixels vs the last checked frame (the sliver at the edge), far below the 1% gate. It was caught by the **confirmation look**, not the pixel gate. Without it, this removal would have been missed.
- The cup had been removed earlier (at home): logged, no push (not a watched item).

**Bug: stale alert from an offline camera.** The same departure also sent "You left your hair tie on the cam3!": cam 3 had been unplugged since the night before, and the check used its last known state. Fix: the forgotten-item check skips cameras that are offline (not heard from in 30 s).

**Dashboard:** the away/home pills and the Set away / I'm home button now work on every tab (they only worked on Live).

## [server] Dashboard redesign: Home / History / Stats (Dec 6, 2026, ~2:30 PM)

**Why:** the old dashboard was four tabs of debug output (Live with YOLO boxes and frame ids, a separate Setup page with a zone editor, a raw Events list, Metrics). It answered "what is the server doing?", not the user's questions: *what's on my desk right now, which things will it remind me about, did anything happen while I was out?*

**Now three pages on one shared layout** (`templates/base.html`, `static/app.css`, `static/common.js`):
- **Top bar on every page:** Home / Away state (with "alerts in 25 s" while arming), who's home from live location, and one **I'm leaving / I'm back** button.
- **Home:** a card per camera with its latest photo, **what's on it now** (on the ones it reminds you about), what it reminds you about, and warnings in plain words (offline since..., not calibrated, camera moved -> recalibrate). **Edit** opens a side panel: name, "Anything left on this surface" switch or pick specific items (chips: standard names + everything ever seen on that camera + type your own), and calibration steps with a **Calibrate now** button. **Refresh photo** asks the camera for a snap over MQTT (`POST /api/snap/<cam>`). Right column: a live "What's been happening" feed in sentences ("You left your lighter on Desk", "Lighter was taken from Desk"), routine person-seen events hidden.
- **History:** grouped by day, filters (All / Items / Alerts / Home & away / People seen), camera, item search, photos open full size, sent badge, "Show older" paging (`/api/events` gained `types`, `cam`, `before`).
- **Stats:** the metrics page, restyled: tiles (on-camera filtering, Claude/alert/YOLO latency, tokens), frame funnel, Claude calls per hour, trial accuracy, event counts, per-camera counters.
- Light and dark mode follow the OS. Cards update in place (the photo only swaps when there's a new frame), so nothing flickers on the 2 s poll. Old URLs (`/zones`, `/events`, `/metrics`) redirect.

**Bug caught in the browser:** the page layout class `.home` also matched the "Home" status chip (`chip-state home`) and turned it into a 440 px grid. Renamed the layout to `.home-grid`.

**Also:** `tools/trials.py` runs labeled accuracy trials: it picks a balanced random sequence (put an item down / take one away / reach in and touch nothing), you do it, it checks what the system concluded after the confirmation look and records correct/incorrect + time to detect in a new `trials` table (shown on Stats). `tools/metrics_report.py` prints the write-up numbers (text or `--md` table; medians/p95 by nearest rank, same as the Stats page). `./run_all.sh` for demo day: warns if the Mac isn't on the hotspot (cameras would show offline) or the server is already running, keeps the Mac awake (`caffeinate -i`: one logged Claude call took 51 minutes, most likely the laptop sleeping mid-call; it's why the Stats page uses medians), starts everything and opens the dashboard.

**Cam 2 "offline" after the Target trip (Dec 6, ~3:00 PM):** the Mac was on the hotspot (172.20.10.3) and the server was up, but no camera appeared: nothing in ARP / ping sweep, no MQTT status. The hotspot was on **channel 149 (5 GHz)**: "Maximize Compatibility" was off, the Mac joined fine, and the 2.4 GHz-only ESP32-S3s couldn't see the network at all (they reboot every 20 s and retry, so they join by themselves once it's fixed). `run_all.sh` now reads the Mac's current Wi-Fi channel and warns on 5 GHz.

## [server] Missed wallet reminder, core items, ask from anywhere, Items page (Dec 6, 2026, ~4 PM)

**Bug (live): set away with the wallet in frame, no reminder.** The DB showed why: a forgotten-item alert for the wallet went out at 3:26:23; we came back and left again at 3:29:12 and 3:29:59. Both later departures found the wallet, but the **5-minute cooldown** per (type, camera, item) swallowed them. A time cooldown is the wrong rule for reminders: what you mean is "don't tell me twice *on the same trip*". Now: **each item is reminded once per departure** (a per-trip set, cleared every time away mode turns on). Removal, intrusion and battery alerts keep the 5-minute cooldown (those can repeat within one trip).

**Core items.** Wallet, keys and ID card are watched on **every** camera by default (`core_items` setting, editable from the bar on Home). Each camera's Edit panel now says "Always: your core items" and offers extras "on this camera only", or "anything left here". Reminders for a camera = core ∪ its extras.

**Ask from anywhere (Telegram free text).** "where are my keys?", "is my calculator on cam3?", "did I take my wallet?", "what's on the desk?", "what did I leave behind?".
- Design: **Claude only routes the question** (text-only call -> `{intent, items, camera}` against the list of known items and camera names). The **answer is built from SQLite**: current camera states and added/removed events, with times ("on Desk since 3:12 PM", "taken from cam3 at 3:29 PM"). The LLM never makes up where something is.
- **Before saying "no"**, the bot snaps the camera over MQTT, waits up to 8 s for the photo (falls back to the latest frame if < 30 s old) and asks Claude "is a calculator in this photo?". Found -> "Yes, just checked" + photo. This covers small items the pixel gate missed.
- These calls are counted as `query_*` metrics, separate from the detection `llm_*` numbers on Stats.
- Tested with a fake Telegram and the real Claude API: keys on cam2 ok; wallet on cam3 -> yes ok; calculator not in the log -> found by the fresh look ok; "did I take my wallet" -> no, it's on cam3 ok; ID card -> taken at 3:29 PM ok; "what's on cam3" lists items with on core ones ok; "wallet on cam2?" -> no, but on cam3 ok; weather question -> examples of what to ask ok.

**Items page (activity monitor).** One row per item ever seen: on which camera now (green), or when it was taken (orange if its camera is offline), how often it was brought in / taken, and if it's reminded about. Click -> its timeline (brought into view / taken / left behind + if you were reminded), photos open full size. Filters: on a camera now / taken away / reminders, plus search. `/where` uses the same lookup.

**Tests:** scripted rules tests updated (a second departure reminds again; the same trip doesn't repeat; core items count on every camera; editing core items changes the next check). All suites pass: rules, watched items, location, confirmation look, "anything" mode.

**Bug caught in the browser:** every item on the Items page was tagged "cam1" because cam1 is set to "anything". The tag now only names cameras that remind about that item explicitly (core or extra).

## [server] Hotspot on 5 GHz again; run_all.sh now blocks (Dec 7, 2026, ~2 PM)

Cam 3 wouldn't connect after a reset. Same cause as Dec 6: the hotspot was on channel 149 (5 GHz) because Maximize Compatibility was off, so only the Mac had joined. `run_all.sh` did print a warning, but kept going and the server log scrolled it away. Now the network check **stops and waits** (Enter = check again, `s` = start anyway, e.g. for `fake_cam.py`), and 60 s after start the script prints which cameras have checked in. The README has a numbered startup checklist (iPhone -> Mac -> `./run_all.sh` -> cameras -> dashboard).

## [server + firmware] "Camera moved" false alarm; cameras can use the home Wi-Fi (Dec 7, 2026, ~2:45 PM)

**False "did the camera move?" warning on cam 1.** Cam 1 (coffee table) was calibrated at 2:13 PM; with a chess set, a controller and a phone on the table the picture was **59%** different from the calibration, above the 40% "camera moved" threshold. The camera hadn't moved. Measured on all frames since each calibration: objects covering a close-up surface reach 0.65, while real moves on plain surfaces can be as low as 0.18 (cam 3: blank wall -> dark desk mat; brightness-normalized flat surfaces look alike). We tried "fraction of the picture that still matches" (grid cells, with a ±2 px shift tolerance): still overlapping (objects: 0.23-1.0; moved: 0.0-0.60). **Pixels can't tell the two apart.**

**Fix:** Claude already gets the calibration photo and the current photo on every check, so the same call now also answers `"moved"`: did the camera itself move or turn (different surface or angle), ignoring objects, hands, lighting? No extra call. Tested with the real API on real frame pairs: objects covering the table (59%) -> not moved, 2/2 runs; cam 2 and cam 3 after being moved -> moved, 2/2; same view on Dec 5 -> not moved. One borderline frame (same dark table, paper towel roll elsewhere) said not moved, and on one ambiguous cam 1 frame the answer **flipped** between runs. So the warning needs **≥ 40% pixel difference AND Claude's last 2 answers both "moved"**: the confirmation look that follows every change supplies the second answer for free. After a server restart, a still picture that is ≥ 40% off gets asked twice so the warning comes back. Scripted test (`test_moved_logic`): objects -> no warning; moved -> warning after the 2nd answer; restart -> back after 2 calls, then no more; recalibrate -> gone. Existing suites still pass (rules test updated: camera departure is off by default since Dec 5, the test now turns it on).

**Home Wi-Fi for the cameras.** The cameras only knew the hotspot: in a real install they'd go offline the moment your phone leaves. `config.h` can now name a second network (`WIFI2_SSID` / `WIFI2_PASS`, optional `WIFI2_SERVER_IP`). On boot and after losing Wi-Fi, the camera scans once and joins the first known network in range, **home Wi-Fi first, hotspot as fallback** (priority, not signal strength: it must be on the laptop's network, and at home that's the home Wi-Fi), then finds the laptop again by mDNS (it may be a new network). Without `WIFI2_*` the firmware behaves exactly as before. `run_all.sh` no longer refuses a non-hotspot network (it still stops on a 5 GHz hotspot). Needs a reflash of each camera; not compiled on this Mac (no ESP32 core installed here).

## [firmware] 2026-12-07 (Mon) ~3 PM - all 3 cams on home Wi-Fi + hotspot fallback; flashing lessons

- Reflashed cams 1-3 with the dual-network firmware (`WIFI2_*` = home Wi-Fi first, hotspot as fallback; laptop found by
  mDNS `Ryans-MacBook-Pro-244.local` on either). All three came online on the Mac at home (RSSI −26...−35 dBm).
- **Rule:** cameras and the Mac must be on the **same** network. At home both on home Wi-Fi; in class no home Wi-Fi is in
  range, so the cams fall back to the hotspot and the Mac must be on the hotspot too.

**Flashing lessons (these boards, Windows, arduino-cli):**
- Auto-reset into the bootloader doesn't work while our firmware is printing logs (`Invalid head of packet 0x1B`).
  Manual: hold BOOT, tap RST, release BOOT -> the board re-enumerates on a new COM port (COM7/8/9 here) -> upload works.
- After flashing from download mode the board often **stays in the bootloader**. Instead of RST/replug:
  `esptool --chip esp32s3 -p COMx --before no-reset --after watchdog-reset chip-id` boots the new firmware.
- "ESP32 Family Device" in `arduino-cli board list` is just the native-USB port name - shown both in the bootloader and
  while running. Confirm a board is running from the dashboard (uptime resetting), not from the port name.
- Serial over the native USB port was unreliable from scripts (no bytes / USB re-enumeration); the dashboard + MQTT
  status were a better health check than the serial log.
- Weak Wi-Fi (< about −70 dBm) caused ~30 s stalls (HTTP/MQTT timeouts) without a reboot -> keep the hotspot phone central.
- winget's Mosquitto installer also starts a Windows **service** on localhost:1883 that silently swallowed test commands
  (only relevant when testing on the Windows laptop).

## [server] Location departure: first live test, radius 150 m -> 50 m (Dec 7, 2026, ~4:15 PM)

**First real test of location departure** (until now every departure had been the button). Walked out of the apartment with only the phone: no reminder. Two causes:
1. **Home had never been set.** The dashboard said "Home not set": `/sethome` was sent three times, but the location itself never was (the location screen was opened, but "Send My Current Location" wasn't tapped). Telegram only asks for location permission the first time you send one, which is also why there was no Location entry in Settings -> Telegram yet. After sending it: "Home set", live location shared, the server got updates every few seconds.
2. **150 m was too far.** A walk down the block didn't reach it (no departure logged while live updates were arriving). 150 m was chosen to be safe against GPS jitter, but it meant two blocks before anything happened.

**Fix:** a 50 m radius that accounts for GPS accuracy. Each fix has an uncertainty (±m); we use **distance − accuracy = the closest you could be**. Leave when even that is > 50 m (so a vague indoor fix, e.g. 80 m ±40, can't fake a departure and arm intrusion alerts while you're home); come back when it's ≤ 30 m (a vague fix at home still counts as home). Hysteresis 50/30. Each fix's distance and accuracy is now recorded as a metric (never coordinates) so the next walk test can be checked afterwards. `test_location` updated for the new rule (incl. both vague-fix cases); all suites pass.

**Live walk test passed (~4:30 PM):** walked out with only the phone -> departure at **55 m** -> forgotten-item reminders arrived. Feedback: the bot also said "You left home (55 m away). Away mode ON...", and "Welcome home" / "Got your live location" on other updates. Removed all three: the app is about your stuff, not your whereabouts, so leaving only shows up as the reminder (if something was left). `/sethome` setup replies, `/away` / `/home` replies and `/status` (with distance) stay. Checked through the bot handler with alerts stubbed: share at home -> silent; 80 m -> silent, away ON, reminders only; back -> silent, away OFF.

## [server] Dashboard down to Home + History (Dec 7, 2026, ~4:45 PM)

Removed the **Items** and **Stats** pages. Items repeated what History already shows (what came and went, with photos), and Telegram answers "where is my X" anyway; Stats was a page of numbers nobody uses day to day. The write-up numbers still come from `tools/metrics_report.py` (same metrics, events and trials tables). Removed with them: `/api/items*`, `/api/metrics`, their CSS and helper code; `/items`, `/stats` and `/metrics` redirect to History / Home so old links still work. The item lookups behind Telegram questions (`server/items.py`) stay.

## [server] Video-demo run: "no AirPods reminder?" + old photos in answers (Dec 7, 2026, ~4:55 PM)

**Scenario filmed:** leaving for the gym with wallet, keys and ID card, forgetting the AirPods case (on the Desk, cam 3). It felt like no reminder came. **The reminder was sent**: departure at 4:44:24 PM (location, 64 m), "You left your airpods case on the Desk!" 0.9 s later, marked delivered. A "laptop battery low" alert arrived 7 s after it and pushed it up the chat, so it was missed. For the video: keep the laptop plugged in.

Two real problems found while checking:
1. **Reminder photo was 1.5 h old.** It used the zone's clean baseline, which only moves when the zone's items change; nothing on the Desk had changed since 3:19 PM. Now it uses the camera's latest frame with nobody in it from the last 30 s (cameras send one every few seconds while running), falling back to the baseline. Same for photos on log answers ("yes, your X is on the desk", "what's on the kitchen table").
2. **"No" answers keep the last-seen photo.** "Where's my wallet?" answered "I don't see your wallet" with the photo of the last time it was seen (wallet still in it). I first switched this to the fresh photo of the now-empty spot, then changed it back after feedback: the photo of where you last left it is the useful one. The caption now says so ("Last seen on the Coffee Table (photo): taken at 4:42 PM."); the fresh photo is only used when there is no last-seen photo.

**Wording:** "fresh look" is now only said when it finds the item ("Yes, I just took a fresh look: ..."). A "no" is just "Your wallet isn't on any camera." + "Last seen on ... taken at ..."; the interim "Taking a fresh look..." message is gone (Telegram's "sending photo..." indicator covers the few seconds). Checked with the fake-Telegram harness and real Claude (medication on the Desk? -> no + last-seen Kitchen Table photo with the bottle; AirPods on Desk -> yes + current Desk photo); all scratchpad suites pass.

## [both] Cleanup before submission (Dec 7, 2026, evening)

- No emojis anywhere in the project. The bot's messages, the alerts and the dashboard now use plain text ("Yes, your keys are on the Desk", "You left your airpods case on the Desk!"). The dashboard feed shows a small colored dot per event instead of an emoji.
- Rewrote the code comments to be short and plain, and removed em dashes, arrows and other special characters from comments and docs. Every file still has the AI-use header. A script checked that only comments changed (code compared with comments and docstrings stripped, against the previous commit).
- README rewritten for submission: names, setup, how to run, libraries, AI use.
