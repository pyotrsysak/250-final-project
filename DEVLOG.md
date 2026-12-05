# Dev Log — "Did I Forget It?"

## M0 — Scaffold (Dec 5, 2026)

**What:** Created server-dev branch with full project scaffold: Flask app with `/api/frame` endpoint, SQLite schema, YOLO/LLM/bot/MQTT stubs, fake_cam.py for testing without hardware, minimal web dashboard.

**Decisions:**
- HTTP for images (too large for MQTT), MQTT for commands/status (lightweight pub/sub).
- SQLite for simplicity — no ORM, just raw SQL via a thin db.py helper.
- fake_cam.py posts webcam frames using the same protocol as real ESP32 cameras, so server development doesn't block on firmware.
- All thresholds/timings configurable via constants at top of files.

**Status:** Flask serves frames, fake_cam posts to /api/frame, frames saved to disk + SQLite, dashboard shows latest frame per camera.

## M2 — Detection loop (Dec 5, 2026, ~3 PM)

**What:** YOLOv8n (pretrained COCO, CPU) runs on every incoming frame. Results (`person_present`, boxes, inference ms) go into `frames.yolo_json`; `yolo_ms` and `pipeline_lag_ms` go into `metrics`. Live dashboard polls `/api/live` every 1 s and draws person/object boxes + zone rectangles as an SVG overlay. Camera `captured`/`sent` counters (from HTTP headers and MQTT status) are stored per camera → "bandwidth saved" on the dashboard.

**Decisions:**
- **YOLO runs in one background worker thread (`server/pipeline.py`), not in the HTTP handler.** The ESP32's POST returns in a few ms instead of waiting ~40 ms+ for inference, so cameras never stall. One worker = no 3× parallel inference fighting over the CPU, and frames are processed in arrival order (matters for baselines in M5).
- **Backpressure:** if ≥4 frames are queued, `during` frames skip YOLO. `start`/`settled`/`snap`/`patrol` are always processed because zone + rules logic needs them.
- `pipeline.wait_for_frame(cam, after_ts)` lets the Telegram `/snap` command (M3) block until the requested photo arrives and is processed.
- Measured: YOLOv8n ≈ 33–45 ms/frame on CPU (M-series MacBook), ~3.6 s one-time warmup at startup.

**What broke / fixes:**
- Port 5000 is owned by macOS AirPlay Receiver (ControlCenter) → **server now runs on port 8000.** Firmware `config.h` must use 8000.
- `brew services start mosquitto` failed: Homebrew ships no config file. Added `server/mosquitto.conf` (listener on 0.0.0.0:1883, anonymous — Mosquitto 2.x only listens on localhost by default, so ESP32s couldn't connect). `run_server.sh` starts it.
- `tools/fake_cam.py` from M0 had a `SyntaxError` (`global` after use) — fixed.

## M3 — Telegram vertical slice (Dec 5, 2026, ~3 PM)

**What:** Bot with `/snap [cam|zone]`, `/status`, `/where`, `/history`, `/away`, `/home`, `/battery`, `/recalibrate`, `/testalert`, `/help`. Push alerts go through a new `server/notify.py`. `fake_cam.py` now subscribes to `home/cam/{id}/cmd` and answers `{"snap":true}` like the real firmware will.

**How `/snap` works:** bot publishes `{"snap":true}` (plus `{"goto":N}` first for a cam-1 patrol zone) → camera POSTs a `snap` frame → YOLO worker processes it → `pipeline.wait_for_frame()` wakes the bot → reply with the photo, YOLO boxes + zones drawn on it (or cropped to the zone for `/snap desk`). If the camera doesn't answer in 8 s, the bot replies with the latest stored frame and says how old it is.

**Decisions:**
- **Long polling** (bot makes outbound requests to Telegram) → works on the phone hotspot / any network, no port forwarding or public IP.
- **Push alerts are separate from the bot.** `notify.send_alert()` uses Telegram's plain HTTPS Bot API from its own sender thread, so the rules engine / YOLO worker can fire alerts from any thread without touching the bot's asyncio loop, and a slow upload never blocks processing. It records `alert_latency_ms` and marks `events.notified`.
- **Allowlist:** only IDs in `TELEGRAM_ALLOWED_IDS` get answers; anyone else is ignored but their ID is logged — which is also how we find our own IDs.
- Bot handlers wrapped so one exception replies "⚠️ Something broke" instead of killing the bot.

**Measured:** `/snap` end-to-end with fake_cam on localhost ≈ 0.08 s (MQTT → POST → YOLO → photo ready). Real cameras will add Wi-Fi + capture time.

**What broke / fixes:**
- python-telegram-bot's `run_polling()` in a background thread needs its own event loop and `stop_signals=None` (signal handlers only work in the main thread).
- First `/snap` test timed out because Mosquitto wasn't running — the 8 s fallback kicked in as designed.
- **Security fix:** `httpx` (inside python-telegram-bot) logs every request URL at INFO, and Telegram URLs contain the bot token → the token was printed in the server log. Set the `httpx` logger to WARNING in `app.py`.
- **Live test from phone on cellular (3:45 PM):** `/snap 2` → MQTT snap → fake cam POSTed a `snap` frame within the same second → photo back on phone; whole command incl. Telegram upload ≈ 2.5 s. `/testalert` push delivered in ≈ 1.6 s. Allowlist confirmed: messages from an unlisted ID were ignored and logged.
