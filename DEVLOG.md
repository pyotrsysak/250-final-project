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
