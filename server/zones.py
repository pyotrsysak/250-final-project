# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Item tracking for each camera.

Each camera watches one surface, so the whole frame is the zone (cam 1 gets one per patrol preset).
Zones are made automatically, and the user just names them and picks take-with items on the Home page.
Each zone has a calibration photo of the empty surface, taken when you press Calibrate or from the
first clean frame after a recalibrate.

For every still frame we skip the zone if YOLO is fairly sure a person is over it. Otherwise we do a
quick 96x72 pixel diff against the last frame Claude checked. If enough changed, Claude gets the
calibration photo and the new one and lists what's on the surface that wasn't there before. That list
is the zone's state, and comparing it to the last list gives us what was added or removed. If the call
fails or Claude says a hand is in the way, nothing gets updated and a later frame tries again.

Runs on its own thread so slow Claude calls don't hold up YOLO. One worker, so zones update in frame order.
"""

import io
import os
import json
import time
import queue
import logging
import threading

import numpy as np
from PIL import Image, ImageFilter

from server.db import get_db, record_metric

log = logging.getLogger(__name__)

# Settings (can override in .env)
DIFF_KINDS = {"settled", "patrol"}                              # only these frames can change zone state
DIFF_SIZE = (96, 72)                                            # crops get shrunk to this before diffing
PIXEL_DELTA = int(os.getenv("ZONE_PIXEL_DELTA", 25))           # how much a pixel (0-255) has to change to count
ZONE_CHANGE_FRAC = float(os.getenv("ZONE_CHANGE_FRAC", 0.01))   # fraction of changed pixels that counts as a change
# On cam 2 quiet frames were 0.000-0.002 and removing a lighter was 0.03, so 1% still catches pens.
PERSON_SKIP_CONF = float(os.getenv("PERSON_SKIP_CONF", 0.6))    # YOLO person this sure over the zone means skip it
ANY_ITEM = "anything"                                           # take-with entry that means remind about any new object
DEFAULT_TAKE_WITH = [ANY_ITEM]
LLM_RETRY_S = float(os.getenv("ZONE_LLM_RETRY_S", 60))   # seconds before asking again about a blocked/failed picture
# Second look this many seconds after a change, even if nothing moved since (0 turns it off).
# The first frame is often taken right as the hand leaves, and since we only ask Claude again when
# the picture changes, one wrong answer would stick forever.
CONFIRM_S = float(os.getenv("ZONE_CONFIRM_S", 10))
# For the "camera moved, recalibrate" warning. Pixels alone can't tell a moved camera (0.54-0.92 different
# from the calibration) from big objects on a close-up surface (a chess set and a controller gave 0.59).
# So the picture has to be at least this different and Claude's last MOVED_VOTES answers all have to say
# the view changed. One answer isn't enough because Claude flips on unclear frames.
STALE_CALIB_FRAC = float(os.getenv("ZONE_STALE_CALIB_FRAC", 0.4))
MOVED_VOTES = 2

# Per zone, the (crop, ts) of the last Claude call that came back blocked or failed. With a frame every
# 5 s, a hand resting on the desk or a covered camera would cost a Claude call on every frame without it.
_last_unusable = {}
_confirm_due = {}     # per zone, when the second look is due
_calib_diff = {}      # per zone, the latest pixel diff vs the calibration photo
_calib_cache = {}     # per zone, (calib frame id, calib crop) so we don't decode the calibration every frame
_moved_votes = {}     # per zone, Claude's last MOVED_VOTES "did the camera move?" answers, newest last

_q = queue.Queue()
_worker = None


# ------------------------------------------------------------------ worker
def submit(frame, yolo):
    """Called by the YOLO pipeline for every processed frame."""
    if frame["kind"] in DIFF_KINDS:
        _q.put((frame, yolo))


def start():
    global _worker
    if _worker is None:
        _worker = threading.Thread(target=_run, name="zones", daemon=True)
        _worker.start()


def queue_depth():
    return _q.qsize()


def busy():
    """True while a frame is queued or still being checked. Rules uses this to wait for zones to settle."""
    return _q.unfinished_tasks > 0


def _run():
    while True:
        frame, yolo = _q.get()
        try:
            process_frame(frame, yolo)
        except Exception as e:
            log.exception(f"[zones] Error on frame {frame.get('id')}: {e}")
        finally:
            _q.task_done()


# ------------------------------------------------------------------ core logic
def process_frame(frame, yolo):
    zones = get_zones_for_cam(frame["cam_id"], frame.get("preset", 0))
    if not zones:
        return
    img = Image.open(frame["path"]).convert("RGB")
    W, H = img.size
    persons = yolo.get("detections", [])
    sure_persons = [d for d in persons if d["confidence"] >= PERSON_SKIP_CONF]
    guesses = persons + yolo.get("hints", [])

    for z in zones:
        if is_zone_occluded(z, sure_persons, W, H):
            log.info(f"[zones] '{z['name']}' occluded by a person in frame {frame['id']}, baseline frozen")
            record_metric("zone_occluded", 1)
            continue

        crop = crop_zone(img, z)
        hints = [f"{d['class']} {d['confidence']:.2f}" for d in guesses if _overlaps(z, d, W, H)]
        calib = get_calibration(z)
        if calib is None:
            _calibrate(z, frame, crop, hints)
            continue

        cached = _calib_cache.get(z["id"])
        if not cached or cached[0] != calib["frame_id"]:
            cached = _calib_cache[z["id"]] = (calib["frame_id"], crop_zone(Image.open(calib["path"]).convert("RGB"), z))
        calib_crop = cached[1]
        _note_calib_diff(z, diff_fraction(calib_crop, crop))

        # Quick check first: has the picture changed since the last frame Claude looked at?
        base = get_baseline(z["id"]) or calib
        base_crop = crop_zone(Image.open(base["path"]).convert("RGB"), z)
        frac = diff_fraction(base_crop, crop)
        record_metric("zone_diff_frac", frac)
        confirming = False
        # If the picture is way off from the calibration but we don't have MOVED_VOTES answers yet (like right
        # after a restart), ask Claude anyway. Skip this if a second look is already due since that will answer it.
        view_check = (_calib_diff[z["id"]] >= STALE_CALIB_FRAC and z["id"] not in _confirm_due
                      and len(_moved_votes.get(z["id"], [])) < MOVED_VOTES)
        if frac < ZONE_CHANGE_FRAC and view_check:
            confirming = True     # don't schedule a second look after this one
            log.info(f"[zones] '{z['name']}' {_calib_diff[z['id']]:.0%} different from the calibration "
                     f"asking Claude whether the camera moved")
        elif frac < ZONE_CHANGE_FRAC:
            due = _confirm_due.get(z["id"])
            if not (due and frame["ts"] >= due):
                # Nothing changed, so keep the same baseline. Refreshing it every quiet frame would let a slow
                # change sneak in. Lighting drift eventually crosses the threshold and costs one Claude check.
                log.info(f"[zones] '{z['name']}' unchanged (diff {frac:.3f} < {ZONE_CHANGE_FRAC})")
                continue
            confirming = True
            log.info(f"[zones] '{z['name']}' CONFIRM: second look at a still frame after the last change")
        else:
            log.info(f"[zones] '{z['name']}' CHANGED (diff {frac:.3f}) vs frame {base['frame_id']}, LLM vs calibration")
        if _skip_llm_retry(z, crop):
            continue
        from server import llm
        state = get_zone_state(z["id"])
        known = state["items"] if state else []
        result = llm.new_objects(calib_crop, crop, known, z["name"], hints)
        if result is None or result["blocked"]:
            _last_unusable[z["id"]] = (crop, time.time())
            if result is None:
                log.warning(f"[zones] LLM failed for '{z['name']}', will retry on a later frame")
            else:   # Claude saw a hand or arm that YOLO missed, so treat it like occluded
                log.info(f"[zones] '{z['name']}' blocked (Claude) in frame {frame['id']}, baseline frozen")
                record_metric("zone_occluded_llm", 1)
            continue
        _last_unusable.pop(z["id"], None)
        _note_moved_vote(z, result.get("moved", False))
        if confirming or CONFIRM_S <= 0:
            _confirm_due.pop(z["id"], None)
        else:
            _confirm_due[z["id"]] = frame["ts"] + CONFIRM_S

        # present is everything that isn't in the calibration photo. added/removed compare it to last time.
        present = result["present"]
        added = [i for i in present if i not in known]
        removed = [i for i in known if i not in present]
        from server import rules
        for item in added:
            rules.log_event("item_added", zone_id=z["id"], item=item, frame_id=frame["id"],
                            details={"zone": z["name"], "diff": round(frac, 3)})
        for item in removed:
            eid = rules.log_event("item_removed", zone_id=z["id"], item=item, frame_id=frame["id"],
                                  details={"zone": z["name"], "diff": round(frac, 3)})
            rules.on_item_removed(z, item, frame, eid)   # only alerts while away
        update_zone_state(z["id"], present, frame["id"])
        update_baseline(z["id"], frame["id"])
        log.info(f"[zones] '{z['name']}' now has: {present or 'nothing new'} (+{added} -{removed})")


def _note_calib_diff(z, frac):
    was = calib_status(z["id"])[1]
    _calib_diff[z["id"]] = frac
    _log_if_stale(z, was)


def _note_moved_vote(z, moved):
    was = calib_status(z["id"])[1]
    _moved_votes[z["id"]] = (_moved_votes.get(z["id"], []) + [bool(moved)])[-MOVED_VOTES:]
    _log_if_stale(z, was)


def _log_if_stale(z, was_stale):
    if calib_status(z["id"])[1] and not was_stale:
        log.warning(f"[zones] '{z['name']}': the camera seems to have moved (picture {_calib_diff[z['id']]:.0%} "
                    f"different from the calibration, Claude agrees). Clear the surface and Calibrate again.")


def calib_status(zone_id):
    """Returns (latest diff vs calibration or None, camera moved?) for the Home page camera cards.
    We only say the camera moved when the picture is very different from the calibration and Claude's
    last MOVED_VOTES answers all agree. Big objects on the surface change the picture a lot too, but
    Claude says the view is the same for those."""
    d = _calib_diff.get(zone_id)
    votes = _moved_votes.get(zone_id, [])
    return d, (d is not None and d >= STALE_CALIB_FRAC and len(votes) == MOVED_VOTES and all(votes))


def _skip_llm_retry(z, crop):
    """True if Claude already came back blocked or failed on almost this same picture within LLM_RETRY_S."""
    prev = _last_unusable.get(z["id"])
    if prev and time.time() - prev[1] < LLM_RETRY_S and diff_fraction(prev[0], crop) < ZONE_CHANGE_FRAC:
        log.info(f"[zones] '{z['name']}' same picture as the last blocked/failed LLM call, not asking again yet")
        return True
    return False


def _calibrate(z, frame, crop, hints=()):
    """No calibration yet (new zone or Recalibrate was pressed), so this frame becomes the background.
    Everything visible now counts as background and later anything else gets reported as new. We still
    make one Claude call to check that no hand is in the picture and to log what the background has."""
    from server import llm
    if _skip_llm_retry(z, crop):
        return
    result = llm.list_zone_items(crop, z["name"], hints)
    if result is None or result["blocked"]:
        _last_unusable[z["id"]] = (crop, time.time())
        log.info(f"[zones] '{z['name']}' calibration {'blocked' if result else 'failed'} "
                 f"(frame {frame['id']}), will retry on a later frame")
        return
    _last_unusable.pop(z["id"], None)
    db = get_db()
    db.execute("UPDATE zones SET calib_frame_id=? WHERE id=?", (frame["id"], z["id"]))
    db.commit()
    db.close()
    update_baseline(z["id"], frame["id"])
    update_zone_state(z["id"], [], frame["id"])   # nothing is new compared to itself
    _calib_diff[z["id"]] = 0.0
    _moved_votes.pop(z["id"], None)
    log.info(f"[zones] '{z['name']}' CALIBRATED on frame {frame['id']} (background has: {result['present'] or 'nothing'})")


def diff_fraction(a, b):
    """Fraction of pixels that changed between two crops of the same zone.

    Both get converted to grayscale, shrunk to 96x72 and lightly blurred to get rid of JPEG noise. We
    subtract each image's mean brightness so auto-exposure or a lamp turning on doesn't count as a change,
    then count the pixels that differ by more than PIXEL_DELTA.
    """
    def prep(im):
        g = im.convert("L").resize(DIFF_SIZE, Image.BILINEAR).filter(ImageFilter.GaussianBlur(1))
        arr = np.asarray(g, dtype=np.float32)
        return arr - arr.mean()
    return float(np.mean(np.abs(prep(a) - prep(b)) > PIXEL_DELTA))


# ------------------------------------------------------------------ helpers
def get_zones_for_cam(cam_id, preset=0):
    """Zones for a camera or patrol preset. Makes the full-frame zone the first time it's needed."""
    db = get_db()
    q = "SELECT * FROM zones WHERE cam_id=? AND preset=?"
    rows = db.execute(q, (cam_id, preset)).fetchall()
    if not rows:
        name = f"cam{cam_id}" + (f" view {preset}" if preset else "")
        db.execute("INSERT INTO zones (cam_id, preset, name, x, y, w, h, take_with_items) "
                   "VALUES (?, ?, ?, 0, 0, 1, 1, ?)", (cam_id, preset, name, json.dumps(DEFAULT_TAKE_WITH)))
        db.commit()
        rows = db.execute(q, (cam_id, preset)).fetchall()
        log.info(f"[zones] Created full-frame zone '{name}' for cam {cam_id} preset {preset}")
    db.close()
    return [dict(r) for r in rows]


def ensure_camera_zones():
    """At startup, make sure every camera has its full-frame zone so the Home page can name it."""
    db = get_db()
    cam_ids = [r["id"] for r in db.execute("SELECT id FROM cameras ORDER BY id").fetchall()]
    db.close()
    for cam_id in cam_ids:
        get_zones_for_cam(cam_id, 0)


def is_full_frame(zone):
    return zone['x'] <= 0.01 and zone['y'] <= 0.01 and zone['w'] >= 0.98 and zone['h'] >= 0.98


def crop_zone(image, zone):
    """Crop a zone (normalized coords) from a PIL image or an image path."""
    img = Image.open(image) if isinstance(image, str) else image
    w, h = img.size
    return img.crop((int(zone['x'] * w), int(zone['y'] * h),
                     int((zone['x'] + zone['w']) * w), int((zone['y'] + zone['h']) * h)))


def jpeg_bytes(img):
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _overlaps(zone, det, image_width, image_height):
    """True if a YOLO box in pixels overlaps a zone in 0-1 coordinates."""
    zx1, zy1 = zone['x'] * image_width, zone['y'] * image_height
    zx2, zy2 = (zone['x'] + zone['w']) * image_width, (zone['y'] + zone['h']) * image_height
    px1, py1, px2, py2 = det['bbox']
    return px1 < zx2 and px2 > zx1 and py1 < zy2 and py2 > zy1


def is_zone_occluded(zone, yolo_detections, image_width, image_height):
    """True if any YOLO person box overlaps this zone."""
    return any(d['class'] == 'person' and _overlaps(zone, d, image_width, image_height)
               for d in yolo_detections)


def get_calibration(zone):
    """The zone's calibration frame as {"frame_id", "path"}, or None."""
    if not zone.get("calib_frame_id"):
        return None
    db = get_db()
    row = db.execute("SELECT id AS frame_id, path FROM frames WHERE id=?", (zone["calib_frame_id"],)).fetchone()
    db.close()
    return dict(row) if row else None


def get_baseline(zone_id):
    """The last frame Claude checked for this zone as {"frame_id", "path"}, or None."""
    db = get_db()
    row = db.execute("SELECT b.frame_id, f.path FROM baselines b JOIN frames f ON b.frame_id=f.id "
                     "WHERE b.zone_id=?", (zone_id,)).fetchone()
    db.close()
    return dict(row) if row else None


def update_baseline(zone_id, frame_id):
    db = get_db()
    db.execute("INSERT OR REPLACE INTO baselines (zone_id, frame_id, ts) VALUES (?, ?, ?)",
               (zone_id, frame_id, time.time()))
    db.commit()
    db.close()


def update_zone_state(zone_id, items, frame_id):
    db = get_db()
    db.execute("INSERT INTO zone_states (zone_id, ts, items, frame_id) VALUES (?, ?, ?, ?)",
               (zone_id, time.time(), json.dumps(items), frame_id))
    db.commit()
    db.close()


def get_zone_state(zone_id):
    """Latest zone state as {"items": [...], "ts", "frame_id"}, or None."""
    db = get_db()
    row = db.execute("SELECT * FROM zone_states WHERE zone_id=? ORDER BY ts DESC LIMIT 1",
                     (zone_id,)).fetchone()
    db.close()
    if row:
        result = dict(row)
        result['items'] = json.loads(result['items'])
        return result
    return None


def recalibrate(zone_id=None):
    """Forget the calibration for one zone, or for all of them if zone_id is None. The next clean frame
    becomes the new background, so clear the surface first."""
    db = get_db()
    if zone_id is None:
        n = db.execute("UPDATE zones SET calib_frame_id=NULL").rowcount
        db.execute("DELETE FROM baselines")
    else:
        n = db.execute("UPDATE zones SET calib_frame_id=NULL WHERE id=?", (zone_id,)).rowcount
        db.execute("DELETE FROM baselines WHERE zone_id=?", (zone_id,))
    db.commit()
    db.close()
    for d in (_calib_diff, _confirm_due, _calib_cache, _moved_votes):
        d.clear() if zone_id is None else d.pop(zone_id, None)
    log.info(f"[zones] Recalibrate: {n} zone(s) will re-calibrate on their next clean frame")
    return n
