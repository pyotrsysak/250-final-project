# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
"""MQTT bridge between the server and the camera nodes (local Mosquitto).

    import mqtt_bridge
    mqtt_bridge.start()                          # once, at server startup (status -> SQLite)
    mqtt_bridge.send_cmd(2, {"snap": True})      # from Flask / Telegram bot
    mqtt_bridge.publish_event({...})             # rules engine -> home/events

Topics (CLAUDE.md §5):
    home/cam/{id}/cmd     <- server   {"snap":true} {"recalibrate":true} {"threshold":0.07} {"mask":[[x,y,w,h]]}
    home/cam/{id}/status  -> server   retained, every 10 s; {"online":false} is the cam's Last Will
    home/events           <- server   every logged event as JSON
"""
import json
import logging
import os
import threading
import time

import paho.mqtt.client as mqtt

import db

log = logging.getLogger("mqtt")
_client = None
_lock = threading.Lock()


def _on_connect(client, userdata, flags, reason_code, properties=None):
    log.info("MQTT connected (%s), subscribing home/cam/+/status", reason_code)
    client.subscribe("home/cam/+/status")


def _on_message(client, userdata, msg):
    try:
        cam_id = int(msg.topic.split("/")[2])
        status = json.loads(msg.payload)
    except (ValueError, IndexError):
        log.warning("bad status on %s: %r", msg.topic, msg.payload[:200])
        return
    if status.get("online") is False:
        log.warning("cam %s went OFFLINE (last will)", cam_id)
        db.execute(
            "INSERT INTO cameras(id,name,status_json) VALUES (?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET status_json=excluded.status_json",
            (cam_id, f"cam{cam_id}", msg.payload.decode()),
        )
        return
    db.execute(
        "INSERT INTO cameras(id,name,last_seen,rssi,status_json) VALUES (?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET last_seen=excluded.last_seen, rssi=excluded.rssi, "
        "status_json=excluded.status_json",
        (cam_id, f"cam{cam_id}", time.time(), status.get("rssi"), msg.payload.decode()),
    )
    cap, sent = status.get("captured"), status.get("sent")
    if cap:
        db.add_metric(f"cam{cam_id}_sent_ratio", sent / cap)


def _get_client(subscribe_status=False):
    """Lazily create one client per process. connect_async + loop_start = auto-reconnect,
    and the server still runs if Mosquitto is down."""
    global _client
    with _lock:
        if _client is None:
            c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"server-{os.getpid()}")
            if subscribe_status:
                c.on_connect = _on_connect
                c.on_message = _on_message
            c.connect_async(os.getenv("MQTT_HOST", "localhost"), int(os.getenv("MQTT_PORT", "1883")))
            c.loop_start()
            _client = c
        return _client


def start():
    """Call once in the Flask process: subscribes to camera status and stores it in SQLite."""
    _get_client(subscribe_status=True)


def send_cmd(cam_id, payload: dict):
    _get_client().publish(f"home/cam/{cam_id}/cmd", json.dumps(payload))
    log.info("cmd -> cam %s: %s", cam_id, payload)


def publish_event(event: dict):
    _get_client().publish("home/events", json.dumps(event))


def wait_for_frame(cam_id, kind="snap", after_ts=None, timeout=8.0):
    """For /snap: send {"snap":true} first, then call this. Returns the new frames row or None."""
    after_ts = after_ts or time.time()
    deadline = time.time() + timeout
    while time.time() < deadline:
        rows = db.query(
            "SELECT * FROM frames WHERE cam_id=? AND kind=? AND ts>? ORDER BY id DESC LIMIT 1",
            (cam_id, kind, after_ts),
        )
        if rows:
            return rows[0]
        time.sleep(0.2)
    return None
