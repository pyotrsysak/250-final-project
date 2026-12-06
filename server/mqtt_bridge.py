# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""MQTT bridge — subscribes to camera status, publishes commands and events."""

import os
import json
import time
import logging
import threading
import paho.mqtt.client as mqtt
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger(__name__)

BROKER = os.getenv('MQTT_BROKER', 'localhost')
PORT = int(os.getenv('MQTT_PORT', 1883))

# Topics
TOPIC_CAM_STATUS = "home/cam/{id}/status"
TOPIC_CAM_CMD = "home/cam/{id}/cmd"
TOPIC_EVENTS = "home/events"
TOPIC_BATTERY = "home/laptop/battery"
TOPIC_PLUG_CMD = "home/plug/cmd"

_client = None


def _on_connect(client, userdata, flags, reason_code, properties=None):
    if reason_code == 0:
        log.info("[mqtt] Connected to broker")
        # Subscribe to all camera status topics
        client.subscribe("home/cam/+/status")
    else:
        log.error(f"[mqtt] Connection failed with code {reason_code}")


def _on_message(client, userdata, msg, properties=None):
    try:
        payload = json.loads(msg.payload.decode())
        log.debug(f"[mqtt] {msg.topic}: {payload}")

        # Handle camera status updates
        if msg.topic.startswith("home/cam/") and msg.topic.endswith("/status"):
            cam_id = msg.topic.split("/")[2]
            # Firmware publishes status *retained* with Last Will {"online":false}. Neither the LWT nor a stale
            # retained copy (delivered on subscribe) means the camera is alive -> don't refresh last_seen.
            if payload.get("online") is False or msg.retain:
                log.info(f"[mqtt] cam {cam_id}: {'offline (last will)' if payload.get('online') is False else 'stale retained status ignored'}")
                return
            from server.db import get_db
            db = get_db()
            db.execute(
                "UPDATE cameras SET last_seen=?, rssi=?, uptime=?, heap=?, "
                "captured=COALESCE(?, captured), sent=COALESCE(?, sent) WHERE id=?",
                (time.time(), payload.get('rssi'), payload.get('uptime'), payload.get('heap'),
                 payload.get('captured'), payload.get('sent'), int(cam_id))
            )
            db.commit()
            db.close()
    except Exception as e:
        log.error(f"[mqtt] Error handling message: {e}")


def start_mqtt():
    """Start the MQTT client in a background thread."""
    global _client
    _client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    _client.on_connect = _on_connect
    _client.on_message = _on_message

    try:
        _client.connect(BROKER, PORT, keepalive=60)
        _client.loop_start()
        log.info(f"[mqtt] Started, connecting to {BROKER}:{PORT}")
    except Exception as e:
        log.warning(f"[mqtt] Could not connect to broker: {e}. MQTT features disabled.")
        _client = None


def publish(topic, payload):
    """Publish a JSON message."""
    if _client is None:
        return
    _client.publish(topic, json.dumps(payload))


def send_cam_command(cam_id, command_dict):
    """Send a command to a specific camera."""
    topic = TOPIC_CAM_CMD.format(id=cam_id)
    publish(topic, command_dict)
    log.info(f"[mqtt] Sent command to cam {cam_id}: {command_dict}")


def publish_event(event_dict):
    """Publish an event to the events topic."""
    publish(TOPIC_EVENTS, event_dict)
