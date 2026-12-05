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

## 2026-12-05 (Sat) — first flash (cam 2)

- Arduino ESP32 core **3.3.13** (not 4.0.0: brand-new major, same risk that made us skip ESP-IDF 6.0 for
  the camera driver). Sketch compiles: 1.1 MB / 3 MB app partition.
- Flash attempt 1 failed (`Invalid head of packet 0x1B`): old firmware's serial logs blocked auto-reset.
  Fix: hold BOOT, tap RST, release BOOT → board enumerates on its native USB port (COM7), upload OK.
  After upload, tap RST once to leave download mode.
- **Pin map confirmed**: `Camera OK. Sensor PID=0x3660`, PSRAM = 8 MB detected. ESP32S3_EYE map works on the FORIOT board.

## 2026-12-05 (Sat) ~15:30 — ✅ M1: real camera end-to-end

- Cam 2 → home Wi-Fi (2.4 GHz) → Flask server on the Windows dev laptop (192.168.1.201:8000).
- **mDNS worked against Windows** (`Pyotr-Laptop.local` resolved), so the IP fallback wasn't needed.
- VGA JPEG q12 ≈ 9.7 KB/frame; POST latency 265–740 ms (RSSI −43 dBm). Frames saved + logged in SQLite, image looks correct
  (vflip fix for OV3660 is right).
- Windows treats home Wi-Fi as a *Public* network → inbound port 8000 needed a firewall allow.
- Tooling note: `arduino-cli monitor` printed nothing when piped; reading COM7 with pyserial (DTR/RTS low) works.
