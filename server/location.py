# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Phone location → departure / arrival (a geofence around home).

The cameras sit right on the surfaces they watch, so they can't see anyone walk out the door.
Instead, each person shares their Telegram **Live Location** with the bot once ("until I turn it
off"). Telegram keeps sending position updates to the bot over the same long-polling connection
(no app, no port forwarding). This module turns those into two events:

  inside → outside the home radius   = departure → rules.go_away("location") → forgotten-item check
  outside → inside the arrive radius = arrival   → rules.go_home("location")

Design choices:
  - Hysteresis: leave at > HOME_RADIUS_M (150 m), come back at < ARRIVE_RADIUS_M (100 m), so GPS
    jitter near the boundary can't flap away/home.
  - Only *crossings* act. A fix at home while you're in manual away mode (demo) doesn't cancel it.
  - Several people: departure only when everyone who is live-sharing is outside; anyone crossing
    back in = arrival.
  - Fixes vaguer than MAX_ACCURACY_M are ignored (a 500 m blob can't say which side you're on).
  - Privacy: only the home point is stored (local SQLite). Fixes are kept in memory as a distance,
    never logged as coordinates, never sent anywhere.
"""

import os
import json
import math
import time
import logging
import threading

from server.db import get_db

log = logging.getLogger(__name__)

HOME_RADIUS_M = float(os.getenv('HOME_RADIUS_M', 150))        # farther than this → you left
ARRIVE_RADIUS_M = float(os.getenv('ARRIVE_RADIUS_M', 100))    # closer than this → you're back
MAX_ACCURACY_M = float(os.getenv('LOCATION_MAX_ACCURACY_M', 100))

_lock = threading.Lock()
_people = {}    # user_id → {"name", "dist_m", "inside", "ts", "live_until"}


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
    """One position fix from Telegram. Returns (event, dist_m):
    event = "left" | "arrived" | "first" (first fix from this person) | None (nothing changed)
            | "no_home" | "inaccurate"."""
    from server import rules
    now = now or time.time()
    home = get_home()
    if not home:
        return "no_home", None
    if accuracy and accuracy > MAX_ACCURACY_M:
        log.info(f"[location] {name}: fix ignored (±{accuracy:.0f} m)")
        return "inaccurate", None
    dist = _haversine_m(home["lat"], home["lon"], lat, lon)

    with _lock:
        prev = _people.get(user_id)
        was_inside = prev["inside"] if prev else None
        if was_inside is False:
            inside = dist < ARRIVE_RADIUS_M
        else:
            inside = dist <= HOME_RADIUS_M
        _people[user_id] = {"name": name, "dist_m": dist, "inside": inside, "ts": now,
                            "live_until": live_until or now}
        # Everyone still live-sharing (plus this fix) is outside?
        everyone_out = all(not p["inside"] for uid, p in _people.items()
                           if uid == user_id or p["live_until"] > now)

    event = "first" if prev is None else None
    if not inside and was_inside is not False and everyone_out and not rules.is_away():
        log.info(f"[location] {name} left home ({dist:.0f} m > {HOME_RADIUS_M:.0f} m) → departure")
        rules.go_away(reason="location", t0=now, extra={"who": name, "distance_m": round(dist)})
        event = "left"
    elif inside and was_inside is False and rules.is_away():
        log.info(f"[location] {name} arrived home ({dist:.0f} m) → away mode off")
        rules.go_home(reason="location")
        event = "arrived"
    else:
        log.info(f"[location] {name}: {dist:.0f} m from home ({'inside' if inside else 'outside'})")
    return event, dist


def status(now=None):
    """For the dashboard / Telegram /status."""
    now = now or time.time()
    with _lock:
        people = [{"name": p["name"], "dist_m": round(p["dist_m"]), "inside": p["inside"],
                   "age_s": round(now - p["ts"]), "live": p["live_until"] > now}
                  for p in _people.values()]
    return {"home_set": get_home() is not None, "people": people,
            "home_radius_m": HOME_RADIUS_M}
