# Dev Log — "Did I Forget It?"

## M0 — Scaffold (Dec 5, 2026)

**What:** Created server-dev branch with full project scaffold: Flask app with `/api/frame` endpoint, SQLite schema, YOLO/LLM/bot/MQTT stubs, fake_cam.py for testing without hardware, minimal web dashboard.

**Decisions:**
- HTTP for images (too large for MQTT), MQTT for commands/status (lightweight pub/sub).
- SQLite for simplicity — no ORM, just raw SQL via a thin db.py helper.
- fake_cam.py posts webcam frames using the same protocol as real ESP32 cameras, so server development doesn't block on firmware.
- All thresholds/timings configurable via constants at top of files.

**Status:** Flask serves frames, fake_cam posts to /api/frame, frames saved to disk + SQLite, dashboard shows latest frame per camera.
