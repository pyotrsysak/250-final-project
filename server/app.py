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

# --- Config ---
HOST = os.getenv('SERVER_HOST', '0.0.0.0')
PORT = int(os.getenv('SERVER_PORT', 5000))
FRAMES_DIR = os.path.join(os.path.dirname(__file__), '..', os.getenv('FRAMES_DIR', 'frames'))

app = Flask(__name__)

# Ensure frames directory exists
Path(FRAMES_DIR).mkdir(parents=True, exist_ok=True)


# --- Init DB on startup ---
def _init():
    from server.db import init_db
    init_db()

    # Start MQTT (non-blocking, tolerates missing broker)
    from server.mqtt_bridge import start_mqtt
    start_mqtt()

    # Start battery publisher
    from server.mqtt_bridge import publish
    from server.battery import start_battery_publisher
    start_battery_publisher(publish)

    # Start Telegram bot (non-blocking, tolerates missing token)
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
    cam_id = request.headers.get('X-Cam-Id', '0')
    kind = request.headers.get('X-Kind', 'unknown')
    preset = request.headers.get('X-Preset', '0')
    seq = request.headers.get('X-Seq', '0')
    captured = request.headers.get('X-Captured', '0')
    sent = request.headers.get('X-Sent', '0')

    jpeg_data = request.get_data()
    if not jpeg_data:
        return jsonify({"error": "no image data"}), 400

    # Save frame to disk
    ts = time.time()
    filename = f"cam{cam_id}_{int(ts)}_{seq}.jpg"
    filepath = os.path.join(FRAMES_DIR, filename)
    with open(filepath, 'wb') as f:
        f.write(jpeg_data)

    # Insert into database
    from server.db import get_db
    db = get_db()
    db.execute(
        "INSERT INTO frames (cam_id, preset, ts, kind, path) VALUES (?, ?, ?, ?, ?)",
        (int(cam_id), int(preset), ts, kind, filepath)
    )
    # Update camera last_seen
    db.execute(
        "UPDATE cameras SET last_seen=? WHERE id=?",
        (ts, int(cam_id))
    )
    db.commit()
    frame_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.close()

    log.info(f"[frame] cam={cam_id} kind={kind} preset={preset} seq={seq} → {filename} (frame_id={frame_id})")

    # TODO (M2): Run YOLO detection here
    # TODO (M5): Zone/baseline processing here
    # TODO (M6): Rules checks here

    return jsonify({"ok": True, "frame_id": frame_id, "filename": filename}), 200


# ============================================================
# Dashboard routes
# ============================================================
@app.route('/')
def dashboard():
    """Main dashboard — latest frames per camera."""
    from server.db import get_db
    db = get_db()

    cameras = []
    for cam_id in [1, 2, 3]:
        cam = db.execute("SELECT * FROM cameras WHERE id=?", (cam_id,)).fetchone()
        latest_frame = db.execute(
            "SELECT * FROM frames WHERE cam_id=? ORDER BY ts DESC LIMIT 1",
            (cam_id,)
        ).fetchone()
        frame_data = None
        if latest_frame:
            frame_data = dict(latest_frame)
            frame_data['filename'] = os.path.basename(frame_data['path'])
        cameras.append({
            "id": cam_id,
            "name": dict(cam)['name'] if cam else f"cam{cam_id}",
            "last_seen": dict(cam)['last_seen'] if cam else None,
            "rssi": dict(cam)['rssi'] if cam else None,
            "latest_frame": frame_data,
        })

    events = db.execute(
        "SELECT * FROM events ORDER BY ts DESC LIMIT 20"
    ).fetchall()
    db.close()

    return render_template('index.html', cameras=cameras, events=[dict(e) for e in events])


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
