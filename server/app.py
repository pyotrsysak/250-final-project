# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Flask server — receives frames from cameras, runs detection, serves dashboard."""

import os
import sys
import time
import json
import logging
from pathlib import Path

from flask import Flask, request, jsonify, render_template, send_from_directory
from dotenv import load_dotenv

# Add project root to path so we can import server modules
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    datefmt='%H:%M:%S',
)
log = logging.getLogger(__name__)
# httpx (used by python-telegram-bot) logs every request URL at INFO, and Telegram URLs contain
# the bot token. Keep it at WARNING so the token never lands in logs (also stops getUpdates spam).
logging.getLogger("httpx").setLevel(logging.WARNING)

# --- Config ---
HOST = os.getenv('SERVER_HOST', '0.0.0.0')
PORT = int(os.getenv('SERVER_PORT', 8000))  # not 5000: macOS AirPlay Receiver owns it
FRAMES_DIR = os.path.join(os.path.dirname(__file__), '..', os.getenv('FRAMES_DIR', 'frames'))

app = Flask(__name__)

# Ensure frames directory exists
Path(FRAMES_DIR).mkdir(parents=True, exist_ok=True)


# --- Init DB on startup ---
def _init():
    from server.db import init_db
    init_db()

    # Start the YOLO worker (loads + warms up the model in its own thread)
    from server import pipeline
    pipeline.start()

    # Start MQTT (non-blocking, tolerates missing broker)
    from server.mqtt_bridge import start_mqtt
    start_mqtt()

    # Start battery publisher
    from server.mqtt_bridge import publish
    from server.battery import start_battery_publisher
    start_battery_publisher(publish)

    # Push-alert sender (notify.py) + Telegram bot (non-blocking, tolerate missing token)
    from server import notify
    notify.start()
    from server.bot import start_bot
    start_bot()


# ============================================================
# API: receive frames from cameras
# ============================================================
@app.route('/api/frame', methods=['POST'])
def receive_frame():
    """Receive a JPEG frame from a camera node.

    Headers:
        X-Cam-Id: 1|2|3
        X-Kind: start|during|settled|snap|patrol
        X-Preset: preset index (cam 1 patrol, else 0)
        X-Seq: monotonic frame counter
        X-Captured: total frames captured on device
        X-Sent: total frames sent from device
    Body: raw JPEG bytes
    """
    try:
        cam_id = int(request.headers.get('X-Cam-Id', ''))
        preset = int(request.headers.get('X-Preset', '0') or 0)
        seq = int(request.headers.get('X-Seq', '0') or 0)
        captured = int(request.headers.get('X-Captured', '0') or 0)
        sent = int(request.headers.get('X-Sent', '0') or 0)
    except ValueError:
        return jsonify({"error": "bad X-Cam-Id / X-Preset / X-Seq / X-Captured / X-Sent header"}), 400
    kind = request.headers.get('X-Kind', 'unknown')

    jpeg_data = request.get_data()
    if not jpeg_data or jpeg_data[:2] != b'\xff\xd8':
        return jsonify({"error": "body is not a JPEG"}), 400

    # Save frame to disk (ms timestamp so a restarted camera's seq can't collide)
    ts = time.time()
    filename = f"cam{cam_id}_{int(ts * 1000)}_{seq}.jpg"
    filepath = os.path.join(FRAMES_DIR, filename)
    with open(filepath, 'wb') as f:
        f.write(jpeg_data)

    from server.db import get_db
    db = get_db()
    cur = db.execute(
        "INSERT INTO frames (cam_id, preset, ts, kind, path) VALUES (?, ?, ?, ?, ?)",
        (cam_id, preset, ts, kind, filepath)
    )
    frame_id = cur.lastrowid
    # captured/sent counters from the device → bandwidth-saved metric
    db.execute(
        "UPDATE cameras SET last_seen=?, captured=?, sent=? WHERE id=?",
        (ts, captured, sent, cam_id)
    )
    db.commit()
    db.close()

    log.info(f"[frame] cam={cam_id} kind={kind} preset={preset} seq={seq} "
             f"{len(jpeg_data) // 1024}KB → {filename} (frame_id={frame_id})")

    # YOLO / zones / rules happen in the background worker (server/pipeline.py)
    from server import pipeline
    pipeline.submit({"id": frame_id, "cam_id": cam_id, "preset": preset,
                     "kind": kind, "path": filepath, "ts": ts})

    return jsonify({"ok": True, "frame_id": frame_id, "filename": filename}), 200


# ============================================================
# Dashboard routes
# ============================================================
@app.route('/')
def dashboard():
    """Live view. The page itself is static; JS polls /api/live every second."""
    return render_template('index.html', page='live', events=[])


@app.route('/zones')
def zones_page():
    return render_template('index.html', cameras=[], events=[], page='zones')


@app.route('/events')
def events_page():
    from server.db import get_db
    db = get_db()
    events = db.execute("SELECT * FROM events ORDER BY ts DESC LIMIT 100").fetchall()
    db.close()
    return render_template('index.html', cameras=[], events=[dict(e) for e in events], page='events')


@app.route('/metrics')
def metrics_page():
    return render_template('index.html', cameras=[], events=[], page='metrics')


# Serve frame images
@app.route('/frames/<path:filename>')
def serve_frame(filename):
    return send_from_directory(FRAMES_DIR, filename)


# ============================================================
# API: zone management (for dashboard editor)
# ============================================================
@app.route('/api/zones', methods=['GET'])
def get_zones():
    cam_id = request.args.get('cam_id', type=int)
    from server.db import get_db
    db = get_db()
    if cam_id:
        rows = db.execute("SELECT * FROM zones WHERE cam_id=?", (cam_id,)).fetchall()
    else:
        rows = db.execute("SELECT * FROM zones").fetchall()
    db.close()
    return jsonify([dict(r) for r in rows])


@app.route('/api/zones', methods=['POST'])
def create_zone():
    data = request.get_json()
    from server.db import get_db
    db = get_db()
    db.execute(
        "INSERT INTO zones (cam_id, preset, name, x, y, w, h, take_with_items) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (data['cam_id'], data.get('preset', 0), data['name'],
         data['x'], data['y'], data['w'], data['h'],
         json.dumps(data.get('take_with_items', [])))
    )
    db.commit()
    zone_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.close()
    return jsonify({"ok": True, "zone_id": zone_id}), 201


# ============================================================
# API: events
# ============================================================
@app.route('/api/events', methods=['GET'])
def get_events():
    limit = request.args.get('limit', 50, type=int)
    event_type = request.args.get('type')
    from server.db import get_db
    db = get_db()
    if event_type:
        rows = db.execute(
            "SELECT * FROM events WHERE type=? ORDER BY ts DESC LIMIT ?",
            (event_type, limit)
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM events ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()
    db.close()
    return jsonify([dict(r) for r in rows])


# ============================================================
# API: live view (polled by the dashboard every second)
# ============================================================
ONLINE_WINDOW_S = 30   # camera counts as online if heard from (HTTP or MQTT) within this


@app.route('/api/live', methods=['GET'])
def api_live():
    from server.db import get_db
    from server import pipeline, rules
    now = time.time()
    db = get_db()
    out = []
    for cam in db.execute("SELECT * FROM cameras ORDER BY id").fetchall():
        cam = dict(cam)
        # Prefer the latest frame YOLO has finished with, so boxes match the image
        row = db.execute(
            "SELECT * FROM frames WHERE cam_id=? AND yolo_json != '{}' ORDER BY ts DESC LIMIT 1",
            (cam['id'],)).fetchone() or db.execute(
            "SELECT * FROM frames WHERE cam_id=? ORDER BY ts DESC LIMIT 1",
            (cam['id'],)).fetchone()
        frame = None
        if row:
            yolo = json.loads(row['yolo_json'] or '{}')
            frame = {
                "id": row['id'], "url": f"/frames/{os.path.basename(row['path'])}",
                "ts": row['ts'], "kind": row['kind'], "preset": row['preset'],
                "person_present": bool(row['person_present']),
                "detections": yolo.get('detections', []),
                "img_w": yolo.get('img_w'), "img_h": yolo.get('img_h'),
                "inference_ms": yolo.get('inference_ms'),
            }
        zones = [dict(z) for z in db.execute(
            "SELECT id, name, preset, x, y, w, h, take_with_items FROM zones WHERE cam_id=?",
            (cam['id'],)).fetchall()]
        frames_1m = db.execute(
            "SELECT COUNT(*) FROM frames WHERE cam_id=? AND ts > ?", (cam['id'], now - 60)).fetchone()[0]
        out.append({
            **cam,
            "online": bool(cam['last_seen'] and now - cam['last_seen'] < ONLINE_WINDOW_S),
            "frames_last_min": frames_1m,
            "frame": frame,
            "zones": zones,
        })
    db.close()
    return jsonify({"server_ts": now, "away": rules.is_away(),
                    "queue_depth": pipeline.queue_depth(), "cameras": out})


# ============================================================
# API: cameras status
# ============================================================
@app.route('/api/cameras', methods=['GET'])
def get_cameras():
    from server.db import get_db
    db = get_db()
    rows = db.execute("SELECT * FROM cameras").fetchall()
    db.close()
    return jsonify([dict(r) for r in rows])


# ============================================================
# Main
# ============================================================
if __name__ == '__main__':
    _init()
    log.info(f"[server] Starting on {HOST}:{PORT}")
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
