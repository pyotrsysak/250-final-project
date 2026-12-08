# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Main Flask server. Cameras POST frames to /api/frame, which saves them and hands them to the
background workers (YOLO, zone checks, rules). This file also serves the dashboard and its JSON API."""

import os
import sys
import time
import json
import logging
from pathlib import Path

from flask import Flask, request, jsonify, render_template, send_from_directory, redirect
from dotenv import load_dotenv

# Put the repo root on the path so the server.* imports work when this is run as a script
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    datefmt='%H:%M:%S',
)
log = logging.getLogger(__name__)
# python-telegram-bot uses httpx, which logs every request URL at INFO. Those URLs contain the bot
# token, so we turn httpx down to WARNING to keep the token out of the log. It also cuts the getUpdates spam.
logging.getLogger("httpx").setLevel(logging.WARNING)

# --- Config ---
HOST = os.getenv('SERVER_HOST', '0.0.0.0')
PORT = int(os.getenv('SERVER_PORT', 8000))  # macOS AirPlay already uses port 5000, so we use 8000
FRAMES_DIR = os.path.join(os.path.dirname(__file__), '..', os.getenv('FRAMES_DIR', 'frames'))

app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True   # template edits show up on refresh without a restart

# Make the frames folder if it isn't there yet
Path(FRAMES_DIR).mkdir(parents=True, exist_ok=True)


# --- Startup: database and background threads ---
def _init():
    from server.db import init_db
    init_db()

    # YOLO worker. It loads and warms up the model on its own thread.
    from server import pipeline, zones
    zones.ensure_camera_zones()   # each camera gets one full-frame zone, named on the Home page
    pipeline.start()
    zones.start()   # zone diff and LLM worker, fed by the pipeline
    from server import rules
    rules.start()   # checks departure and away mode once a second

    # Start MQTT in the background. The server still runs if the broker isn't up.
    from server.mqtt_bridge import start_mqtt
    start_mqtt()

    # Laptop battery publisher (psutil)
    from server.mqtt_bridge import publish
    from server.battery import start_battery_publisher
    start_battery_publisher(publish)

    # Alert sender (notify.py) and the Telegram bot. Both run in the background and the server
    # still starts if the token is missing.
    from server import notify
    notify.start()
    from server.bot import start_bot
    start_bot()


# ============================================================
# API: receive frames from cameras
# ============================================================
@app.route('/api/frame', methods=['POST'])
def receive_frame():
    """Takes one JPEG from a camera node. The body is the raw JPEG bytes.

    Headers: X-Cam-Id (1 to 3), X-Kind (start, during, settled, snap or patrol), X-Preset (patrol
    preset on cam 1, otherwise 0), X-Seq (frame counter), and X-Captured / X-Sent (how many frames
    the camera has captured and sent since it booted).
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

    # Save to disk. The ms timestamp in the name keeps files unique even if a camera reboots and its seq restarts.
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
    # the camera's captured/sent counters, used for the bandwidth-saved metric
    db.execute(
        "UPDATE cameras SET last_seen=?, captured=?, sent=? WHERE id=?",
        (ts, captured, sent, cam_id)
    )
    db.commit()
    db.close()

    log.info(f"[frame] cam={cam_id} kind={kind} preset={preset} seq={seq} "
             f"{len(jpeg_data) // 1024}KB saved as {filename} (frame_id={frame_id})")

    # YOLO, zones and rules run in the background worker (server/pipeline.py) so we can reply right away
    from server import pipeline
    pipeline.submit({"id": frame_id, "cam_id": cam_id, "preset": preset,
                     "kind": kind, "path": filepath, "ts": ts})

    return jsonify({"ok": True, "frame_id": frame_id, "filename": filename}), 200


# ============================================================
# Dashboard routes
# ============================================================
@app.route('/')
def dashboard():
    """Home page with a card for each camera and the recent activity feed. The page itself is static
    and its JS polls /api/live every 2 s."""
    return render_template('home.html', page='home')


@app.route('/history')
def history_page():
    return render_template('history.html', page='history')


@app.route('/api/core_items', methods=['GET', 'PUT'])
def api_core_items():
    """Gets or sets the core items, the things every camera reminds you about when you leave (see server/items.py)."""
    from server import items
    if request.method == 'PUT':
        data = request.get_json(force=True) or {}
        if not isinstance(data.get('items'), list):
            return jsonify({"error": "send {\"items\": [...]}"}), 400
        return jsonify({"core": items.set_core(data['items'])})
    return jsonify({"core": items.get_core()})


# Old page URLs redirect to the current pages so old bookmarks still work
@app.route('/zones')
def zones_page():
    return redirect('/')


@app.route('/events')
def events_page():
    return redirect('/history')


@app.route('/metrics')
@app.route('/stats')
def metrics_page():
    return redirect('/')


@app.route('/items')
def items_page():
    return redirect('/history')


@app.route('/api/snap/<int:cam_id>', methods=['POST'])
def api_snap(cam_id):
    """For the "Refresh photo" button. Asks the camera over MQTT for a frame right now, like Telegram /snap."""
    from server import mqtt_bridge
    mqtt_bridge.send_cam_command(cam_id, {"snap": True})
    return jsonify({"ok": True})


# Serve frame images
@app.route('/frames/<path:filename>')
def serve_frame(filename):
    return send_from_directory(FRAMES_DIR, filename)


# ============================================================
# API: zone management (dashboard zones editor)
# ============================================================
def _zone_payload(data, partial=False):
    """Checks and cleans up zone JSON from the editor. Coordinates are normalized to 0-1.
    With partial=True only the fields that were sent get checked."""
    out = {}
    if 'name' in data or not partial:
        name = str(data.get('name', '')).strip()
        if not name:
            raise ValueError("zone needs a name")
        out['name'] = name[:40]
    if any(k in data for k in ('x', 'y', 'w', 'h')) or not partial:
        x, y, w, h = (float(data[k]) for k in ('x', 'y', 'w', 'h'))
        x, y = min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0)
        w, h = min(max(w, 0.0), 1.0 - x), min(max(h, 0.0), 1.0 - y)
        if w < 0.02 or h < 0.02:
            raise ValueError("zone too small")
        out.update(x=x, y=y, w=w, h=h)
    if 'take_with_items' in data or not partial:
        from server.llm import normalize_item
        items = sorted({normalize_item(i) for i in data.get('take_with_items', []) if str(i).strip()})
        out['take_with_items'] = json.dumps(items)
    return out


@app.route('/api/vocab', methods=['GET'])
def get_vocab():
    from server.llm import ITEM_VOCABULARY
    return jsonify(ITEM_VOCABULARY)


@app.route('/api/zones', methods=['GET'])
def get_zones():
    """Lists the zones (all of them, or one camera's) with their latest items and baseline frame."""
    cam_id = request.args.get('cam_id', type=int)
    from server.db import get_db
    db = get_db()
    rows = db.execute("SELECT * FROM zones" + (" WHERE cam_id=?" if cam_id else "") + " ORDER BY id",
                      (cam_id,) if cam_id else ()).fetchall()
    out = []
    for r in rows:
        z = dict(r)
        z['take_with_items'] = json.loads(z['take_with_items'] or '[]')
        st = db.execute("SELECT items, ts FROM zone_states WHERE zone_id=? ORDER BY ts DESC LIMIT 1",
                        (z['id'],)).fetchone()
        z['items'] = json.loads(st['items']) if st else None
        z['state_ts'] = st['ts'] if st else None
        b = db.execute("SELECT frame_id, ts FROM baselines WHERE zone_id=?", (z['id'],)).fetchone()
        z['baseline_frame_id'] = b['frame_id'] if b else None
        out.append(z)
    db.close()
    return jsonify(out)


@app.route('/api/zones', methods=['POST'])
def create_zone():
    data = request.get_json(force=True)
    try:
        cam_id = int(data['cam_id'])
        z = _zone_payload(data)
    except (KeyError, ValueError, TypeError) as e:
        return jsonify({"error": str(e)}), 400
    from server.db import get_db
    db = get_db()
    cur = db.execute(
        "INSERT INTO zones (cam_id, preset, name, x, y, w, h, take_with_items) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (cam_id, int(data.get('preset', 0)), z['name'], z['x'], z['y'], z['w'], z['h'], z['take_with_items']))
    db.commit()
    zone_id = cur.lastrowid
    db.close()
    log.info(f"[zones] Created zone {zone_id} '{z['name']}' on cam {cam_id}: {z}")
    return jsonify({"ok": True, "zone_id": zone_id}), 201


@app.route('/api/zones/<int:zone_id>', methods=['PUT'])
def update_zone(zone_id):
    data = request.get_json(force=True)
    try:
        z = _zone_payload(data, partial=True)
    except (KeyError, ValueError, TypeError) as e:
        return jsonify({"error": str(e)}), 400
    if not z:
        return jsonify({"error": "nothing to update"}), 400
    from server.db import get_db
    from server import zones
    db = get_db()
    db.execute(f"UPDATE zones SET {', '.join(k + '=?' for k in z)} WHERE id=?", (*z.values(), zone_id))
    db.commit()
    db.close()
    if 'x' in z:
        zones.recalibrate(zone_id)   # zone moved or resized, so the old baseline crop doesn't line up anymore
    return jsonify({"ok": True})


@app.route('/api/zones/<int:zone_id>', methods=['DELETE'])
def delete_zone(zone_id):
    from server.db import get_db
    db = get_db()
    db.execute("DELETE FROM baselines WHERE zone_id=?", (zone_id,))
    db.execute("DELETE FROM zone_states WHERE zone_id=?", (zone_id,))
    db.execute("UPDATE events SET zone_id=NULL WHERE zone_id=?", (zone_id,))   # keep the events, just unlink them from the zone
    db.execute("DELETE FROM zones WHERE id=?", (zone_id,))
    db.commit()
    db.close()
    log.info(f"[zones] Deleted zone {zone_id}")
    return jsonify({"ok": True})


@app.route('/api/recalibrate', methods=['POST'])
def api_recalibrate():
    """Resets the baseline for one zone. With no zone_id it resets all of them and also tells every
    camera to take a new reference frame."""
    data = request.get_json(silent=True) or {}
    from server import zones, mqtt_bridge
    zone_id = data.get('zone_id')
    n = zones.recalibrate(int(zone_id) if zone_id else None)
    if not zone_id:
        for cam_id in (1, 2, 3):
            mqtt_bridge.send_cam_command(cam_id, {"recalibrate": True})
    return jsonify({"ok": True, "cleared": n})


@app.route('/api/latest_frame', methods=['GET'])
def latest_frame():
    """Newest frame for a camera and preset, used as the zone editor background."""
    cam_id = request.args.get('cam_id', type=int)
    preset = request.args.get('preset', 0, type=int)
    from server.db import get_db
    db = get_db()
    row = db.execute("SELECT * FROM frames WHERE cam_id=? AND preset=? ORDER BY ts DESC LIMIT 1",
                     (cam_id, preset)).fetchone()
    db.close()
    if not row:
        return jsonify(None)
    yolo = json.loads(row['yolo_json'] or '{}')
    return jsonify({"id": row['id'], "url": f"/frames/{os.path.basename(row['path'])}", "ts": row['ts'],
                    "kind": row['kind'], "img_w": yolo.get('img_w'), "img_h": yolo.get('img_h')})


# ============================================================
# API: events
# ============================================================
@app.route('/api/events', methods=['GET'])
def get_events():
    limit = request.args.get('limit', 50, type=int)
    event_type = request.args.get('type')
    types = [t for t in request.args.get('types', '').split(',') if t]    # comma-separated list, used by the History filters
    item = request.args.get('item')
    cam = request.args.get('cam', type=int)
    before = request.args.get('before', type=float)      # for paging with the "Show older" button
    from server.db import get_db
    db = get_db()
    where, args = [], []
    if cam:
        where.append("(z.cam_id=? OR json_extract(e.details, '$.cam_id')=?)"); args.extend([cam, cam])
    if before:
        where.append("e.ts<?"); args.append(before)
    if event_type:
        where.append("e.type=?"); args.append(event_type)
    if types:
        where.append(f"e.type IN ({','.join('?' * len(types))})"); args.extend(types)
    if item:
        where.append("e.item LIKE ?"); args.append(f"%{item}%")
    rows = db.execute(
        "SELECT e.*, z.name AS zone_name, f.path AS frame_path FROM events e "
        "LEFT JOIN zones z ON z.id=e.zone_id LEFT JOIN frames f ON f.id=e.frame_id "
        + (("WHERE " + " AND ".join(where)) if where else "") + " ORDER BY e.ts DESC LIMIT ?",
        (*args, limit)).fetchall()
    db.close()
    out = []
    for r in rows:
        e = dict(r)
        e['details'] = json.loads(e['details'] or '{}')
        e['frame_url'] = f"/frames/{os.path.basename(e.pop('frame_path'))}" if e.get('frame_path') else None
        # Say where it happened by name (like "desk") instead of a zone id. Falls back to camN when the event has no zone.
        cam_id = e['details'].get('cam_id')
        e['where'] = e.pop('zone_name') or (f"cam{cam_id}" if cam_id else None)
        out.append(e)
    return jsonify(out)


# ============================================================
# API: live view (the Home page polls this every 2 s)
# ============================================================
ONLINE_WINDOW_S = 30   # a camera is online if we heard from it (HTTP or MQTT) in the last 30 s


@app.route('/api/live', methods=['GET'])
def api_live():
    from server.db import get_db
    from server import pipeline, rules
    from server import zones as zones_mod
    now = time.time()
    db = get_db()
    out = []
    for cam in db.execute("SELECT * FROM cameras ORDER BY id").fetchall():
        cam = dict(cam)
        # Use the newest frame YOLO is done with so the boxes match the picture, else just the newest frame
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
                # only person boxes. Older frames can still have other YOLO classes, which weren't reliable.
                "detections": [d for d in yolo.get('detections', []) if d.get('class') == 'person'],
                "img_w": yolo.get('img_w'), "img_h": yolo.get('img_h'),
                "inference_ms": yolo.get('inference_ms'),
            }
        zones = []
        for z in db.execute("SELECT id, name, preset, x, y, w, h, take_with_items, calib_frame_id FROM zones WHERE cam_id=?",
                            (cam['id'],)).fetchall():
            z = dict(z)
            st = db.execute("SELECT items FROM zone_states WHERE zone_id=? ORDER BY ts DESC LIMIT 1",
                            (z['id'],)).fetchone()
            z['items'] = json.loads(st['items']) if st else []
            z['calibrated'] = z.pop('calib_frame_id') is not None
            z['seen_items'] = [r[0] for r in db.execute(
                "SELECT item FROM events WHERE zone_id=? AND type='item_added' AND item IS NOT NULL "
                "GROUP BY item ORDER BY MAX(ts) DESC LIMIT 20", (z['id'],)).fetchall()]
            z['calib_diff'], z['calib_stale'] = zones_mod.calib_status(z['id'])
            zones.append(z)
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
    from server import items as items_mod
    return jsonify({"server_ts": now, "away": rules.is_away(), "presence": rules.status(),
                    "queue_depth": pipeline.queue_depth(), "core_items": items_mod.get_core(),
                    "zones_queue": zones_mod.queue_depth(), "cameras": out})


@app.route('/api/away', methods=['GET', 'POST'])
def api_away():
    """GET returns the presence/away status. POST {"away": true or false} sets it by hand (the dashboard button)."""
    from server import rules
    if request.method == 'POST':
        body = request.get_json(silent=True) or {}
        if 'away' not in body:
            return jsonify({"ok": False, "error": "body must be {\"away\": true|false}"}), 400
        rules.set_away(bool(body['away']))
    return jsonify({"ok": True, **rules.status()})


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
