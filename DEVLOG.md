# DEVLOG

## 2026-12-05 (Sat) ~14:30 — M0 scaffold + M1 firmware

**Did**
- Repo scaffold: `.gitignore`, `.env.example`, `requirements.txt`, `server/schema.sql`, `server/db.py`.
- `server/app.py`: Flask `POST /api/frame` (raw JPEG + `X-Cam-Id/X-Kind/X-Preset/X-Seq/X-Captured/X-Sent`),
  saves to `data/frames/cam{id}/`, logs to SQLite `frames`, updates `cameras.last_seen`. Minimal live dashboard at `/`.
- `tools/fake_cam.py`: simulated node (webcam or image folder) using the exact firmware protocol.
  `--mode change` implements the same IDLE→MOTION→SETTLING state machine planned for the ESP32 (M4).
- `firmware/cam_node/`: M1 sketch — camera init (ESP32S3_EYE pin map), Wi-Fi, mDNS server lookup with IP
  fallback, POST every 2 s with protocol headers.
- `server/mosquitto.conf` for M4 MQTT.

**Verified**: on Windows dev box, fake_cam → server → SQLite → `/api/cameras`, `/api/latest/2.jpg`, dashboard all 200;
non-JPEG body correctly rejected with 400.

**Decisions**
- Server port **8000**, not Flask's default 5000: macOS AirPlay Receiver occupies 5000 → ESP32 would get 403s.
- Mosquitto 2.x listens on localhost only by default → custom conf with `listener 1883 0.0.0.0`.
- `config.h` is gitignored (Wi-Fi password); `config.example.h` is committed.
- Camera at VGA / JPEG q12, `CAMERA_GRAB_LATEST` so every capture is fresh, PSRAM frame buffers.
- One SQLite connection per call + WAL mode → safe across Flask/MQTT/bot threads with no ORM.
