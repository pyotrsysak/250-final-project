# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Departure detection, forgotten-item alerts, away mode, cooldowns."""

import time
import json
import logging
from server.db import get_db

log = logging.getLogger(__name__)

# --- Configuration ---
DEPARTURE_TIMEOUT_S = 20       # No person for this long → departure
COOLDOWN_S = 300               # Same (type, zone, item) alert at most once per 5 min

# --- State ---
_away_mode = False
_last_person_seen = 0.0        # Timestamp of last person detection
_cooldowns = {}                # (type, zone_id, item) → last_notified timestamp


def is_away():
    return _away_mode


def set_away(away):
    global _away_mode
    _away_mode = away
    log.info(f"[rules] Away mode {'ON' if away else 'OFF'}")


def person_seen():
    """Call when YOLO detects a person in any camera."""
    global _last_person_seen
    _last_person_seen = time.time()


def check_departure():
    """Check if everyone has left. Returns True if departure just detected."""
    global _away_mode
    if _away_mode:
        return False
    if _last_person_seen == 0:
        return False
    elapsed = time.time() - _last_person_seen
    if elapsed > DEPARTURE_TIMEOUT_S:
        _away_mode = True
        log_event('departure', details={"elapsed_s": round(elapsed, 1)})
        log.info(f"[rules] Departure detected after {elapsed:.0f}s with no person")
        return True
    return False


def check_forgotten_items():
    """After departure, check zones for take-with items still present.

    Returns list of (zone_name, item, frame_path) tuples for alerting.
    """
    forgotten = []
    db = get_db()
    zones = db.execute("SELECT * FROM zones").fetchall()
    for zone in zones:
        take_with = json.loads(zone['take_with_items'])
        if not take_with:
            continue
        # Get latest zone state
        state = db.execute(
            "SELECT * FROM zone_states WHERE zone_id=? ORDER BY ts DESC LIMIT 1",
            (zone['id'],)
        ).fetchone()
        if not state:
            continue
        present_items = json.loads(state['items'])
        for item in take_with:
            if item in present_items:
                # Get the frame path for the photo
                frame = db.execute(
                    "SELECT path FROM frames WHERE id=?", (state['frame_id'],)
                ).fetchone()
                frame_path = frame['path'] if frame else None
                if not _in_cooldown('forgotten_item', zone['id'], item):
                    forgotten.append((zone['name'], item, frame_path))
                    _set_cooldown('forgotten_item', zone['id'], item)
                    log_event('forgotten_item', zone_id=zone['id'], item=item,
                              frame_id=state['frame_id'])
    db.close()
    return forgotten


def check_intrusion(person_present, cam_id, frame_id):
    """In away mode, person detected → intrusion alert."""
    if not _away_mode or not person_present:
        return False
    if _in_cooldown('intrusion', cam_id, None):
        return False
    _set_cooldown('intrusion', cam_id, None)
    log_event('intrusion', details={"cam_id": cam_id}, frame_id=frame_id)
    log.info(f"[rules] Intrusion detected on cam {cam_id}")
    return True


def _in_cooldown(event_type, zone_id, item):
    key = (event_type, zone_id, item)
    last = _cooldowns.get(key, 0)
    return (time.time() - last) < COOLDOWN_S


def _set_cooldown(event_type, zone_id, item):
    key = (event_type, zone_id, item)
    _cooldowns[key] = time.time()


def log_event(event_type, zone_id=None, item=None, frame_id=None, details=None):
    """Insert an event into SQLite ("log everything") and publish it on MQTT home/events.
    Returns the new event id (used to mark it notified once an alert is delivered)."""
    ts = time.time()
    db = get_db()
    cur = db.execute(
        "INSERT INTO events (ts, type, zone_id, item, frame_id, details, notified) VALUES (?, ?, ?, ?, ?, ?, 0)",
        (ts, event_type, zone_id, item, frame_id, json.dumps(details or {}))
    )
    event_id = cur.lastrowid
    db.commit()
    db.close()
    log.info(f"[event] #{event_id} {event_type}" + (f" item={item}" if item else "")
             + (f" zone={zone_id}" if zone_id else "") + (f" {details}" if details else ""))
    try:
        from server.mqtt_bridge import publish_event
        publish_event({"id": event_id, "ts": ts, "type": event_type, "zone_id": zone_id,
                       "item": item, "frame_id": frame_id, "details": details or {}})
    except Exception as e:
        log.warning(f"[event] MQTT publish failed: {e}")
    return event_id
