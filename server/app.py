# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Flask server — receives frames from cameras, runs detection, serves dashboard."""

import os
import sys
import time
import json
import logging
from pathlib import Path

from flask import Flask, request, jsonify, render_template, send_from_directory, redirect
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
app.config["TEMPLATES_AUTO_RELOAD"] = True   # dashboard edits show up on refresh, no restart

# Ensure frames directory exists
Path(FRAMES_DIR).mkdir(parents=True, exist_ok=True)


# --- Init DB on startup ---
def _init():
    from server.db import init_db
    init_db()

    # Start the YOLO worker (loads + warms up the model in its own thread)
    from server import pipeline, zones
    zones.ensure_camera_zones()   # one full-frame zone per camera (named on the Home page)
    pipeline.start()
    zones.start()   # zone diff + LLM worker (fed by the pipeline)
    from server import rules
    rules.start()   # departure / away-mode tick loop (1 s)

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
    """Home: every camera (photo, what's on it now, what it reminds you about, edit/calibrate) and
    recent activity. Static page; JS polls /api/live every 2 s."""
    return render_template('home.html', page='home')


@app.route('/history')
def history_page():
    return render_template('history.html', page='history')


@app.route('/items')
def items_page():
    """Every item the cameras have seen: where it is now, or when it was taken; its timeline."""
    return render_template('items.html', page='items')


@app.route('/api/items')
def api_items():
    from server import items
    return jsonify(items.all_items())


@app.route('/api/items/<path:item>/timeline')
def api_item_timeline(item):
    from server import items
    return jsonify(items.timeline(item))


@app.route('/api/core_items', methods=['GET', 'PUT'])
def api_core_items():
    """Core items: every camera reminds you about these when you leave (server/items.py)."""
    from server import items
    if request.method == 'PUT':
        data = request.get_json(force=True) or {}
        if not isinstance(data.get('items'), list):
            return jsonify({"error": "send {\"items\": [...]}"}), 400
        return jsonify({"core": items.set_core(data['items'])})
    return jsonify({"core": items.get_core()})


@app.route('/stats')
def stats_page():
    """System numbers (bandwidth filtering, Claude/alert latency, accuracy trials): for the write-up."""
    return render_template('stats.html', page='stats')


# Old addresses (bookmarks, the video script) → new pages
@app.route('/zones')
def zones_page():
    return redirect('/')


@app.route('/events')
def events_page():
    return redirect('/history')


@app.route('/metrics')
def metrics_page():
    return redirect('/stats')


@app.route('/api/snap/<int:cam_id>', methods=['POST'])
def api_snap(cam_id):
    """Dashboard "Refresh photo": ask the camera for an immediate frame (same as Telegram /snap)."""
    from server import mqtt_bridge
    mqtt_bridge.send_cam_command(cam_id, {"snap": True})
    return jsonify({"ok": True})


def _stats(vals):
    """count / median / p95 / max of a list (median+p95, not mean: one laptop-sleep outlier
    of 50 minutes would wreck an average)."""
    if not vals:
        return {"n": 0, "median": None, "p95": None, "max": None}
    v = sorted(vals)
    pick = lambda q: v[min(len(v) - 1, int(round(q * (len(v) - 1))))]
    return {"n": len(v), "median": round(pick(0.5), 1), "p95": round(pick(0.95), 1), "max": round(v[-1], 1)}


@app.route('/api/metrics')
def api_metrics():
    """Numbers for the Stats page and the write-up. ?hours=N window (0 = all time)."""
    from server.db import get_db
    hours = request.args.get('hours', 24, type=float)
    now = time.time()
    since = now - hours * 3600 if hours > 0 else 0
    db = get_db()

    def series(name):
        return [r[0] for r in db.execute("SELECT value FROM metrics WHERE name=? AND ts>?", (name, since))]

    def count(name):
        return db.execute("SELECT COUNT(*) FROM metrics WHERE name=? AND ts>?", (name, since)).fetchone()[0]

    cams = []
    for c in db.execute("SELECT * FROM cameras ORDER BY id").fetchall():
        kinds = dict(db.execute("SELECT kind, COUNT(*) FROM frames WHERE cam_id=? AND ts>? GROUP BY kind",
                                (c['id'], since)).fetchall())
        cams.append({"id": c['id'], "name": c['name'], "online": bool(c['last_seen'] and now - c['last_seen'] < ONLINE_WINDOW_S),
                     "rssi": c['rssi'], "captured": c['captured'] or 0, "sent": c['sent'] or 0,
                     "frames": sum(kinds.values()), "kinds": kinds})
    captured = sum(c['captured'] for c in cams)
    sent = sum(c['sent'] for c in cams)

    # Claude calls per hour (for the bar chart), oldest → newest
    span_h = int(hours) if hours > 0 else max(1, int((now - (db.execute(
        "SELECT MIN(ts) FROM metrics WHERE name='llm_calls'").fetchone()[0] or now)) // 3600) + 1)
    span_h = min(span_h, 72)
    start = now - span_h * 3600
    per_hour = [0] * span_h
    for (ts,) in db.execute("SELECT ts FROM metrics WHERE name='llm_calls' AND ts>?", (start,)):
        per_hour[min(span_h - 1, int((ts - start) // 3600))] += 1

    events = dict(db.execute("SELECT type, COUNT(*) FROM events WHERE ts>? GROUP BY type", (since,)).fetchall())
    pushed = db.execute("SELECT COUNT(*) FROM events WHERE ts>? AND notified=1", (since,)).fetchone()[0]
    out = {
        "hours": hours, "server_ts": now,
        "cameras": cams,
        "on_camera": {"captured": captured, "sent": sent,
                      "saved_pct": round(100 * (1 - sent / captured), 1) if captured else None},
        "funnel": [   # server side, same window: how few frames reach the expensive steps
            # "share" = % of the step above; only where the step really is a subset of it
            {"stage": "Frames received", "n": sum(c['frames'] for c in cams)},
            {"stage": "Still frames pixel-checked", "n": count('zone_diff_frac'), "share": True},
            {"stage": "Sent to Claude", "n": count('llm_calls'), "share": True},
            {"stage": "Events logged (all kinds)", "n": sum(events.values())},
            {"stage": "Pushed to Telegram", "n": pushed, "share": True},
        ],
        "yolo_ms": _stats(series('yolo_ms')),
        "llm_ms": _stats(series('llm_ms')),
        "llm_input_tokens": _stats(series('llm_input_tokens')),
        "llm_output_tokens": _stats(series('llm_output_tokens')),
        "llm_failures": count('llm_failures'),
        "llm_blocked": count('zone_occluded_llm'),
        "alert_latency_ms": _stats(series('alert_latency_ms')),
        "snap_latency_ms": _stats(series('snap_latency_ms')),
        "pipeline_lag_ms": _stats(series('pipeline_lag_ms')),
        "llm_per_hour": {"start": start, "counts": per_hour},
        "events": events,
    }
    try:   # labeled accuracy trials (tools/trials.py), if any were run
        rows = db.execute("SELECT * FROM trials ORDER BY ts").fetchall()
        out["trials"] = [dict(r) for r in rows]
    except Exception:
        out["trials"] = []
    db.close()
    return jsonify(out)


# Serve frame images
@app.route('/frames/<path:filename>')
def serve_frame(filename):
    return send_from_directory(FRAMES_DIR, filename)


# ============================================================
# API: zone management (dashboard zones editor)
# ============================================================
def _zone_payload(data, partial=False):
    """Validate/clean zone JSON from the editor. Coords are normalized 0-1."""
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
    """Zones (optionally for one camera) with their latest state and baseline info."""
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
        zones.recalibrate(zone_id)   # moved/resized → old baseline crop no longer matches
    return jsonify({"ok": True})


@app.route('/api/zones/<int:zone_id>', methods=['DELETE'])
def delete_zone(zone_id):
    from server.db import get_db
    db = get_db()
    db.execute("DELETE FROM baselines WHERE zone_id=?", (zone_id,))
    db.execute("DELETE FROM zone_states WHERE zone_id=?", (zone_id,))
    db.execute("UPDATE events SET zone_id=NULL WHERE zone_id=?", (zone_id,))   # keep history
    db.execute("DELETE FROM zones WHERE id=?", (zone_id,))
    db.commit()
    db.close()
    log.info(f"[zones] Deleted zone {zone_id}")
    return jsonify({"ok": True})


@app.route('/api/recalibrate', methods=['POST'])
def api_recalibrate():
    """Reset baselines (one zone, or all + tell cameras to re-take their reference frame)."""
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
    """Latest frame for a camera/preset (zones editor background)."""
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
    types = [t for t in request.args.get('types', '').split(',') if t]    # several types at once (History filters)
    item = request.args.get('item')
    cam = request.args.get('cam', type=int)
    before = request.args.get('before', type=float)      # paging: "load older"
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
        # Where it happened, in the user's words: the camera's name ("desk"), never a zone id
        cam_id = e['details'].get('cam_id')
        e['where'] = e.pop('zone_name') or (f"cam{cam_id}" if cam_id else None)
        out.append(e)
    return jsonify(out)


# ============================================================
# API: live view (polled by the dashboard every second)
# ============================================================
ONLINE_WINDOW_S = 30   # camera counts as online if heard from (HTTP or MQTT) within this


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
                # person boxes only (older frames may still hold YOLO's other, unreliable classes)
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
    """GET → presence/away status. POST {"away": true|false} → manual toggle (dashboard button)."""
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
