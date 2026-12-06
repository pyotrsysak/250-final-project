# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
"""Flask server: receives JPEG frames from camera nodes (POST /api/frame) and serves the dashboard.

M0 stub: saves frames to disk + SQLite, shows latest frame per camera. YOLO (M2), zones (M5),
rules (M6) hook in at `on_frame()`.
"""
import json
import logging
import os
import time

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

from flask import Flask, abort, jsonify, render_template, request, send_file  # noqa: E402

import db  # noqa: E402
import mqtt_bridge  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

app = Flask(__name__)
FRAMES_DIR = os.path.join(db.DATA_DIR, "frames")
VALID_KINDS = {"start", "during", "settled", "snap", "patrol"}


def _int_header(name, default=None):
    v = request.headers.get(name)
    try:
        return int(v) if v not in (None, "") else default
    except ValueError:
        return default


@app.post("/api/frame")
def api_frame():
    """Protocol (CLAUDE.md §5): raw JPEG body + X-Cam-Id, X-Kind, X-Preset, X-Seq, X-Captured, X-Sent."""
    cam_id = _int_header("X-Cam-Id")
    kind = request.headers.get("X-Kind", "snap")
    body = request.get_data()
    if cam_id is None or not body:
        abort(400, "need X-Cam-Id header and JPEG body")
    if body[:2] != b"\xff\xd8":
        abort(400, "body is not a JPEG")
    if kind not in VALID_KINDS:
        log.warning("cam %s sent unknown kind %r", cam_id, kind)

    preset = _int_header("X-Preset")
    seq = _int_header("X-Seq")
    captured = _int_header("X-Captured")
    sent = _int_header("X-Sent")
    now = time.time()

    cam_dir = os.path.join(FRAMES_DIR, f"cam{cam_id}")
    os.makedirs(cam_dir, exist_ok=True)
    fname = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}_{int(now * 1000) % 1000:03d}_{kind}_{seq}.jpg"
    path = os.path.join(cam_dir, fname)
    with open(path, "wb") as f:
        f.write(body)

    frame_id = db.execute(
        "INSERT INTO frames(cam_id,preset,ts,kind,seq,captured,sent,path) VALUES (?,?,?,?,?,?,?,?)",
        (cam_id, preset, now, kind, seq, captured, sent, os.path.relpath(path, db.ROOT)),
    )
    db.execute(
        "INSERT INTO cameras(id,name,last_seen) VALUES (?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET last_seen=excluded.last_seen",
        (cam_id, f"cam{cam_id}", now),
    )
    log.info("frame #%d cam=%s preset=%s kind=%s seq=%s %dB captured=%s sent=%s",
             frame_id, cam_id, preset, kind, seq, len(body), captured, sent)

    on_frame(frame_id, cam_id, preset, kind, path)
    return jsonify(ok=True, frame_id=frame_id)


def on_frame(frame_id, cam_id, preset, kind, path):
    """Processing pipeline hook. M2: YOLO. M5: zones/baselines/LLM. M6: rules."""
    pass


@app.post("/api/cam/<int:cam_id>/cmd")
def api_cam_cmd(cam_id):
    """Dashboard control -> MQTT, e.g. {"snap":true}, {"recalibrate":true}, {"threshold":0.05}."""
    payload = request.get_json(force=True, silent=True)
    if not isinstance(payload, dict):
        abort(400, "JSON object body required")
    mqtt_bridge.send_cmd(cam_id, payload)
    return jsonify(ok=True)


@app.get("/api/cameras")
def api_cameras():
    cams = db.query("SELECT * FROM cameras ORDER BY id")
    now = time.time()
    for c in cams:
        c["status"] = json.loads(c.pop("status_json") or "{}")
        c["online"] = (c["last_seen"] is not None and now - c["last_seen"] < 30
                       and c["status"].get("online") is not False)
        latest = db.query("SELECT id, ts, kind FROM frames WHERE cam_id=? ORDER BY id DESC LIMIT 1", (c["id"],))
        c["latest_frame"] = latest[0] if latest else None
    return jsonify(cams)


@app.get("/api/frame/<int:frame_id>.jpg")
def frame_jpg(frame_id):
    rows = db.query("SELECT path FROM frames WHERE id=?", (frame_id,))
    if not rows:
        abort(404)
    return send_file(os.path.join(db.ROOT, rows[0]["path"]), mimetype="image/jpeg")


@app.get("/api/latest/<int:cam_id>.jpg")
def latest_jpg(cam_id):
    rows = db.query("SELECT path FROM frames WHERE cam_id=? ORDER BY id DESC LIMIT 1", (cam_id,))
    if not rows:
        abort(404)
    resp = send_file(os.path.join(db.ROOT, rows[0]["path"]), mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/")
def index():
    return render_template("index.html")


if __name__ == "__main__":
    db.init()
    mqtt_bridge.start()
    port = int(os.getenv("SERVER_PORT", "8000"))
    log.info("server on 0.0.0.0:%d  (data: %s)", port, db.DATA_DIR)
    # threaded=True so slow processing on one cam doesn't block the others
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
