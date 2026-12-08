# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Uses phone location to tell when you leave or come home.

The cameras sit right on the surfaces they watch, so they can't see anyone walk out the door. Instead
each person shares their Telegram Live Location with the bot once. Telegram keeps sending position
updates over the same long-polling connection, so there's no app or port forwarding. Going from inside
to outside the home radius is a departure (rules.go_away, which runs the forgotten-item check), and
coming back inside is an arrival (rules.go_home).

Each fix comes with a GPS accuracy, so we use the closest you could be, which is the distance minus the
accuracy. You've left once even that is more than HOME_RADIUS_M (50 m), and you're back once it's within
ARRIVE_RADIUS_M (30 m). Having two radii keeps GPS jitter near the edge from flipping between away and
home. Only crossings do anything, so a fix at home won't cancel a manual /away during a demo. With
several people, departure waits until everyone sharing is outside. We only store the home point. Fixes
are kept in memory as a distance and their coordinates are never logged or sent anywhere.
"""

import os
import json
import math
import time
import logging
import threading

from server.db import get_db

log = logging.getLogger(__name__)

HOME_RADIUS_M = float(os.getenv('HOME_RADIUS_M', 50))         # meters, definitely farther than this means you left
ARRIVE_RADIUS_M = float(os.getenv('ARRIVE_RADIUS_M', 30))     # meters, possibly closer than this means you're back
MAX_ACCURACY_M = float(os.getenv('LOCATION_MAX_ACCURACY_M', 100))   # ignore fixes vaguer than this many meters

_lock = threading.Lock()
_people = {}    # per Telegram user: {"name", "dist_m", "inside", "ts", "live_until"}


def _haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def get_home():
    db = get_db()
    row = db.execute("SELECT value FROM settings WHERE key='home'").fetchone()
    db.close()
    return json.loads(row["value"]) if row else None


def set_home(lat, lon):
    db = get_db()
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('home', ?)",
               (json.dumps({"lat": lat, "lon": lon, "ts": time.time()}),))
    db.commit()
    db.close()
    with _lock:
        _people.clear()       # old distances were measured from the old home
    log.info("[location] Home location set")


def on_location(user_id, name, lat, lon, accuracy=None, live_until=None, now=None):
    """Handles one position fix from Telegram and returns (event, dist_m).
    event is "left", "arrived", "first" (first fix from this person), "no_home", "inaccurate", or
    None if nothing changed."""
    from server import rules
    now = now or time.time()
    home = get_home()
    if not home:
        return "no_home", None
    if accuracy and accuracy > MAX_ACCURACY_M:
        log.info(f"[location] {name}: fix ignored (accuracy {accuracy:.0f} m)")
        return "inaccurate", None
    dist = _haversine_m(home["lat"], home["lon"], lat, lon)
    near = max(0.0, dist - (accuracy or 0))     # the closest you could be, given the GPS uncertainty
    from server.db import record_metric
    record_metric("location_dist_m", dist)      # distances only, never coordinates
    if accuracy:
        record_metric("location_accuracy_m", accuracy)

    with _lock:
        prev = _people.get(user_id)
        was_inside = prev["inside"] if prev else None
        if was_inside is False:
            inside = near <= ARRIVE_RADIUS_M
        else:
            inside = near <= HOME_RADIUS_M
        _people[user_id] = {"name": name, "dist_m": dist, "inside": inside, "ts": now,
                            "live_until": live_until or now}
        # Is everyone who's still sharing (plus this person) outside?
        everyone_out = all(not p["inside"] for uid, p in _people.items()
                           if uid == user_id or p["live_until"] > now)

    event = "first" if prev is None else None
    if not inside and was_inside is not False and everyone_out and not rules.is_away():
        log.info(f"[location] {name} left home ({dist:.0f} m > {HOME_RADIUS_M:.0f} m), departure")
        rules.go_away(reason="location", t0=now, extra={"who": name, "distance_m": round(dist)})
        event = "left"
    elif inside and was_inside is False and rules.is_away():
        log.info(f"[location] {name} arrived home ({dist:.0f} m), away mode off")
        rules.go_home(reason="location")
        event = "arrived"
    else:
        log.info(f"[location] {name}: {dist:.0f} m from home (accuracy {accuracy or 0:.0f} m, "
                 f"{'inside' if inside else 'outside'})")
    return event, dist


def status(now=None):
    """For the dashboard and Telegram /status."""
    now = now or time.time()
    with _lock:
        people = [{"name": p["name"], "dist_m": round(p["dist_m"]), "inside": p["inside"],
                   "age_s": round(now - p["ts"]), "live": p["live_until"] > now}
                  for p in _people.values()]
    return {"home_set": get_home() is not None, "people": people,
            "home_radius_m": HOME_RADIUS_M}
