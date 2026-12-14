# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Rules for leaving home, away mode, forgotten items, intrusion and alert cooldowns.

Every rule logs an event to SQLite and MQTT, but only a few send a Telegram alert. Those are forgotten
items when you leave, motion while you're away, an item taken while you're away, and the laptop getting
unplugged or low on battery while you're away. Intrusion is any motion frame from a camera while away.
YOLO seeing a person only changes the wording of the alert. Forgotten-item reminders go out once per
item every time you leave, low battery once per trip, and other alerts are limited to once per
ALERT_COOLDOWN_SECONDS.

Departure usually comes from phone location (location.py), /away, or the dashboard button. There's also
a camera-based version that's off by default. Cameras only send frames when something moves, so a plain
"no person for N seconds" timer would fire while you sit still at the desk. Instead we remember whether
each camera's last frame had a person in it, and only count the house as empty once every online
camera's last frame has been clear for DEPARTURE_SECONDS.
"""

import os
import time
import json
import logging
import threading

from server.db import get_db


log = logging.getLogger(__name__)

# Settings (.env)
# Camera-based departure is off by default. Our cameras sit right on the surfaces they watch and never
# see anyone walk out, so "no person" really just meant nobody's hand was on the desk.
AUTO_DEPARTURE_CAMERAS = os.getenv('AUTO_DEPARTURE_CAMERAS', '0') == '1'
DEPARTURE_TIMEOUT_S = float(os.getenv('DEPARTURE_SECONDS', 20))   # every camera clear this long counts as leaving
COOLDOWN_S = float(os.getenv('ALERT_COOLDOWN_SECONDS', 300))      # same alert at most once per 5 min
INTRUSION_MIN_CONF = float(os.getenv('INTRUSION_MIN_CONF', 0.5))  # YOLO confidence needed to say "person" instead of "motion"
MOTION_KINDS = ("start", "during")   # frames a camera only sends when it detects motion
SETTLE_WAIT_MAX_S = float(os.getenv('SETTLE_WAIT_MAX_S', 30))     # after leaving, wait at most this long for zones to finish
BATTERY_LOW_PCT = float(os.getenv('BATTERY_LOW_PCT', 20))
# After a manual /away you're usually still walking out the door, so for this long we don't treat you
# as an intruder or count the keys you grab as removed. Location and camera departures don't need this
# because by then you're already outside the home radius or every camera has been empty for a while.
MANUAL_AWAY_GRACE_S = float(os.getenv('MANUAL_AWAY_GRACE_S', 30))
ONLINE_WINDOW_S = 30          # a camera is online if we heard from it (HTTP or MQTT) within this many seconds
TICK_S = 1.0

# State, guarded by _lock
_lock = threading.RLock()
_away_mode = False
_away_since = None
_armed_at = None              # away alerts only count frames captured after this time
_trip_reminded = set()        # (zone_id, item) already reminded about since the last departure
_present = False              # someone has been seen since we last went away
_last_person_seen = 0.0
_all_clear_since = None       # when every online camera's last frame first had nobody in it
_cam_view = {}                # per camera, its last frame as {"ts", "person", "kind", "frame_id"}
_cooldowns = {}               # last alert time for each (type, key, item)
_last_plugged = None
_battery_low_sent = False     # low battery alert already sent this trip
_worker = None


# ------------------------------------------------------------------ public API
def is_away():
    return _away_mode


def status():
    """Snapshot for the dashboard and Telegram /status."""
    loc = _location_status()           # called outside _lock because it reads the DB
    with _lock:
        now = time.time()
        clear_for = now - _all_clear_since if _all_clear_since else None
        return {
            "away": _away_mode, "away_since": _away_since, "present": _present,
            "last_person_ts": _last_person_seen or None,
            "all_clear_for_s": round(clear_for, 1) if clear_for is not None else None,
            "departure_in_s": (round(max(0.0, DEPARTURE_TIMEOUT_S - clear_for), 1)
                               if AUTO_DEPARTURE_CAMERAS and clear_for is not None and _present
                               and not _away_mode else None),
            "departure_timeout_s": DEPARTURE_TIMEOUT_S,
            "alerts_armed_in_s": (round(_armed_at - now, 1) if _away_mode and _armed_at and _armed_at > now
                                  else None),
            "location": loc,
        }


def _location_status():
    try:
        from server import location
        return location.status()
    except Exception as e:                      # don't let the dashboard break over this
        log.warning(f"[rules] location status failed: {e}")
        return None


def set_away(away, manual=True):
    """Manual toggle from Telegram /away and /home or the dashboard button."""
    if away:
        go_away(reason="manual" if manual else "departure")
    else:
        go_home()


def go_home(reason="manual"):
    global _away_mode, _away_since, _armed_at, _present, _all_clear_since
    with _lock:
        was_away = _away_mode
        _away_mode, _away_since, _armed_at = False, None, None
        _present, _all_clear_since = False, None   # re-arms departure for the next time someone is seen
    if was_away:
        log_event('home', details={"reason": reason})
    log.info(f"[rules] Away mode OFF ({reason})")


def go_away(reason="departure", t0=None, clear_for=None, extra=None):
    """Turn on away mode, then check the zones for forgotten items on a background thread."""
    global _away_mode, _away_since, _armed_at, _present, _all_clear_since
    t0 = t0 or time.time()
    with _lock:
        # Sending /away while already away counts as leaving again and checks the cameras again. Before,
        # it did nothing but the bot still said "checking your cameras", so no reminder came.
        # Location and camera departures still only fire once.
        if _away_mode and reason != "manual":
            return
        _away_mode, _away_since = True, t0
        _trip_reminded.clear()      # every departure reminds again, even 2 min after the last one
        _armed_at = t0 + (MANUAL_AWAY_GRACE_S if reason == "manual" else 0)
        _present, _all_clear_since = False, None
    details = {"reason": reason, **(extra or {})}
    if clear_for is not None:
        details["nobody_seen_for_s"] = round(clear_for, 1)
    log_event('departure', details=details)
    log.info(f"[rules] Away mode ON ({reason})")
    threading.Thread(target=_after_departure, args=(t0,), name="departure", daemon=True).start()


def on_frame(frame, yolo):
    """Called by the YOLO pipeline for every processed frame."""
    global _present, _last_person_seen, _all_clear_since
    yolo_ran = not (yolo.get("skipped") or yolo.get("error"))   # a skipped frame tells us nothing about presence
    persons = [d for d in yolo.get("detections", []) if d["class"] == "person"] if yolo_ran else []
    newly_present = False
    with _lock:
        if yolo_ran:
            _cam_view[frame["cam_id"]] = {"ts": frame["ts"], "person": bool(persons),
                                          "kind": frame["kind"], "frame_id": frame["id"]}
        if persons:
            _last_person_seen = frame["ts"]
            _all_clear_since = None
            newly_present = not _present and not _away_mode
            if newly_present:
                _present = True
        away, armed_at = _away_mode, _armed_at
    if newly_present:
        log_event('person_entered', frame_id=frame["id"], details={"cam_id": frame["cam_id"]})
    # Intrusion means a camera saw motion while we're away. YOLO doesn't have to see a person.
    if away and frame["ts"] > armed_at and frame["kind"] in MOTION_KINDS:
        best = max((d["confidence"] for d in persons), default=None)
        check_intrusion(frame, yolo, best)


def on_item_removed(zone, item, frame, event_id):
    """zones.py calls this after logging item_removed. While away it means someone took something.
    We only alert for items this camera reminds you about (core items plus its own list), or for any
    item if it's set to "anything". A cup you don't care about going missing isn't worth a push.
    The event is logged either way."""
    with _lock:
        away, armed_at = _away_mode, _armed_at
    # Only frames captured after alerts were armed. If you grab something on your way out, that frame
    # gets processed a little after departure but was taken before it.
    if not away or frame["ts"] <= armed_at:
        return
    from server import items as items_mod
    anything, watched = items_mod.reminders_for(zone.get("take_with_items"), items_mod.get_core())
    if not anything and item not in watched:
        log.info(f"[rules] {item} removed from {zone['name']} while away, not a watched item, no alert")
        return
    if _in_cooldown('item_removed', zone["id"], item):
        return
    _set_cooldown('item_removed', zone["id"], item)
    from server import notify
    from server.annotate import annotate
    notify.send_alert(f"{item.capitalize()} was removed from the {zone['name']} while you're away.",
                      photo=annotate(frame["path"], zones=[zone], crop_zone=zone),
                      event_id=event_id, t_origin=frame["ts"])


def start():
    global _worker
    if _worker is None:
        _worker = threading.Thread(target=_tick_loop, name="rules", daemon=True)
        _worker.start()
        how = (f"phone location + cameras ({DEPARTURE_TIMEOUT_S:.0f}s clear)" if AUTO_DEPARTURE_CAMERAS
               else "phone location (camera departure off)")
        log.info(f"[rules] Started (departure: {how}, cooldown {COOLDOWN_S:.0f}s)")


# ------------------------------------------------------------------ departure detection
def _online_cams():
    db = get_db()
    rows = db.execute("SELECT id FROM cameras WHERE last_seen > ?", (time.time() - ONLINE_WINDOW_S,)).fetchall()
    db.close()
    return {r["id"] for r in rows}


def check_departure():
    """One tick of the presence state machine. Returns True if a departure just fired."""
    global _all_clear_since
    if not AUTO_DEPARTURE_CAMERAS:
        return False
    online = _online_cams()
    now = time.time()
    with _lock:
        if _away_mode or not _present:
            return False
        views = [_cam_view[c] for c in online if c in _cam_view]
        if not views:
            return False                       # no online camera, so we can't tell and don't guess
        if any(v["person"] for v in views):
            _all_clear_since = None
            return False
        first_clear = _all_clear_since is None
        if first_clear:
            _all_clear_since = now
        clear_for = now - _all_clear_since
    if first_clear:
        log_event('person_left', details={"cameras": sorted(online)})
        return False
    if clear_for >= DEPARTURE_TIMEOUT_S:
        log.info(f"[rules] Departure: no person in any of {sorted(online)} for {clear_for:.0f}s")
        go_away(reason="departure", t0=now, clear_for=clear_for)
        return True
    return False


def _wait_for_settle(t0):
    """After leaving, give the last settled frames time to get through YOLO and the zone checks."""
    from server import pipeline, zones
    deadline = t0 + SETTLE_WAIT_MAX_S
    while time.time() < deadline:
        online = _online_cams()
        with _lock:
            moving = [c for c in online if _cam_view.get(c, {}).get("kind") in ("start", "during")]
        if not pipeline.busy() and not zones.busy() and not moving:
            return True
        time.sleep(0.5)
    log.warning("[rules] Zones didn't settle within %ss after departure, checking with what we have", SETTLE_WAIT_MAX_S)
    return False


def _after_departure(t0):
    try:
        _wait_for_settle(t0)
        check_forgotten_items(t0)
    except Exception as e:
        log.exception(f"[rules] Forgotten-item check failed: {e}")


def check_forgotten_items(t0=None):
    """Send one alert per zone that still has an item it reminds you about.

    A zone reminds you about the core items plus its camera's own list, or about any object that wasn't
    there at calibration if it's set to "anything". There's no 5 minute cooldown here because it ate a
    real reminder when we left twice in 4 minutes. Each departure reminds once per item, and
    _trip_reminded only stops repeats within the same trip.

    Returns a list of (zone_name, [items]) that we alerted about.
    """
    from server import notify
    from server.annotate import annotate
    t0 = t0 or time.time()
    alerted = []
    db = get_db()
    zones = [dict(z) for z in db.execute("SELECT * FROM zones").fetchall()]
    online = _online_cams()
    from server import items as items_mod
    core = items_mod.get_core(db)
    for zone in zones:
        if zone['cam_id'] not in online:
            # Its last frame could be hours old (like if it was unplugged overnight), so don't alert on it
            log.info(f"[rules] Forgotten-item check: skipping '{zone['name']}' (camera {zone['cam_id']} offline)")
            continue
        anything, reminds = items_mod.reminders_for(zone['take_with_items'], core)
        state = db.execute("SELECT * FROM zone_states WHERE zone_id=? ORDER BY ts DESC LIMIT 1",
                           (zone['id'],)).fetchone()
        if not state:
            continue
        items = json.loads(state['items'])
        # With "anything", every object that isn't in the calibration photo counts
        wanted = items if anything else [i for i in items if i in reminds]
        with _lock:
            left = [i for i in wanted if (zone['id'], i) not in _trip_reminded]
            _trip_reminded.update((zone['id'], i) for i in left)
        if not left:
            continue
        # The photo is the camera's latest recent frame with nobody in it, cropped to the zone. If there
        # isn't one, fall back to the zone's baseline, which can be hours old if nothing changed there.
        frame = db.execute("SELECT id, path FROM frames WHERE cam_id=? AND preset IS ? AND person_present=0 "
                           "AND ts > ? ORDER BY id DESC LIMIT 1",
                           (zone['cam_id'], zone['preset'], time.time() - ONLINE_WINDOW_S)).fetchone() \
            or db.execute("SELECT f.id, f.path FROM baselines b JOIN frames f ON f.id=b.frame_id "
                          "WHERE b.zone_id=?", (zone['id'],)).fetchone() \
            or db.execute("SELECT id, path FROM frames WHERE id=?", (state['frame_id'],)).fetchone()
        event_ids = []
        for item in left:
            event_ids.append(log_event('forgotten_item', zone_id=zone['id'], item=item,
                                       frame_id=frame['id'] if frame else None,
                                       details={"zone": zone['name']}))
        what = left[0] if len(left) == 1 else ", ".join(left[:-1]) + " and " + left[-1]
        photo = annotate(frame['path'], zones=[zone], crop_zone=zone) if frame else None
        notify.send_alert(f"You left your {what} on the {zone['name']}!", photo=photo,
                          event_id=event_ids, t_origin=t0)
        alerted.append((zone['name'], left))
    db.close()
    log.info(f"[rules] Forgotten-item check: {alerted or 'nothing left behind'}")
    return alerted


# ------------------------------------------------------------------ other alerts
def check_intrusion(frame, yolo, person_conf=None):
    """Motion on a camera while away sends an intrusion alert with the frame. Cooldown is per camera.
    person_conf is the best YOLO person confidence in the frame, if any. It only changes the wording."""
    cam_id = frame["cam_id"]
    if _in_cooldown('intrusion', cam_id, None):
        return False
    _set_cooldown('intrusion', cam_id, None)
    person = person_conf is not None and person_conf >= INTRUSION_MIN_CONF
    event_id = log_event('intrusion', frame_id=frame["id"],
                         details={"cam_id": cam_id, "kind": frame["kind"],
                                  "person_conf": round(person_conf, 2) if person_conf is not None else None})
    from server import notify
    from server.annotate import annotate
    what = "Person detected" if person else "Motion"
    notify.send_alert(f"{what} on cam{cam_id} while you're away. If that's you, send /home.",
                      photo=annotate(frame["path"], yolo.get("detections", [])),
                      event_id=event_id, t_origin=frame["ts"])
    log.info(f"[rules] Intrusion on cam {cam_id}: {what.lower()} ({frame['kind']} frame)")
    return True


def check_battery():
    """Laptop battery, our virtual sensor. Alerts if it gets unplugged or runs low while away.
    Low battery only alerts once per trip. It used to repeat every 5 min, and a laptop left low over a few
    days sent 184 of them. It can alert again after it's been plugged in or charged back above the limit."""
    global _last_plugged, _battery_low_sent
    import psutil
    batt = psutil.sensors_battery()
    if batt is None:
        return
    plugged = bool(batt.power_plugged)
    was_plugged, _last_plugged = _last_plugged, plugged
    low = not plugged and batt.percent <= BATTERY_LOW_PCT
    if not _away_mode or not low:
        _battery_low_sent = False
    if not _away_mode:
        return
    from server import notify
    if was_plugged and not plugged and not _in_cooldown('unplugged', None, None):
        _set_cooldown('unplugged', None, None)
        eid = log_event('unplugged', details={"pct": batt.percent})
        notify.send_alert(f"Laptop unplugged while you're away (battery {batt.percent:.0f}%).", event_id=eid)
    if low and not _battery_low_sent:
        _battery_low_sent = True
        eid = log_event('battery_low', details={"pct": batt.percent})
        notify.send_alert(f"Laptop battery low ({batt.percent:.0f}%) while you're away.", event_id=eid)


def _tick_loop():
    n = 0
    while True:
        try:
            check_departure()
            if n % 10 == 0:
                check_battery()
        except Exception as e:
            log.exception(f"[rules] tick error: {e}")
        n += 1
        time.sleep(TICK_S)


# ------------------------------------------------------------------ cooldowns + event log
def _in_cooldown(event_type, key, item):
    return (time.time() - _cooldowns.get((event_type, key, item), 0)) < COOLDOWN_S


def _set_cooldown(event_type, key, item):
    _cooldowns[(event_type, key, item)] = time.time()


def log_event(event_type, zone_id=None, item=None, frame_id=None, details=None):
    """Save an event to SQLite and publish it on MQTT home/events.
    Returns the new event id, which is used to mark it notified once the alert goes out."""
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
