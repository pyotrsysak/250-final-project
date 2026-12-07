# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Zones: crops, clean baselines, occlusion handling, and item diffs (CLAUDE.md §6.4).

ONE ZONE PER CAMERA = THE WHOLE FRAME. The OV3660 images are low quality, so each camera sits right
next to the surface it watches (desk, nightstand, door tray) and the whole frame is the area of
interest. Each camera (and each patrol preset of cam 1) gets one full-frame zone, created
automatically; the user only names it ("desk") and ticks its take-with items in its Edit panel on the Home page.
The zone table/logic stays general, so drawn sub-zones would still work.

CALIBRATION MODEL. Each zone has a calibrated BACKGROUND frame (zones.calib_frame_id): the surface
with nothing on it, captured when the user hits Calibrate in its Edit panel on the Home page (or the first clean frame
after startup/recalibrate). The question we ask is "what is on this surface that is NOT part of the
background?" -- any object, named or not, so a pen, a lighter or a mystery box all get flagged.

For every `settled` (or `patrol`) frame, after YOLO, each zone of that camera/preset goes through:

  1. Occluded?  A *confident* YOLO person box (>= PERSON_SKIP_CONF) overlaps the zone -> skip, no LLM
                call. Weaker YOLO guesses inside the zone are only passed to the LLM as "grain of
                salt" hints, and the LLM reports "blocked" itself (better at hands seen from above).
  2. Not calibrated -> this frame becomes the background (unless the LLM says a hand is in the way);
                state = [] (nothing new).
  3. Cheap pixel diff (crop vs the last LLM-checked frame, 96x72 grayscale, brightness-normalized).
       below ZONE_CHANGE_FRAC -> nothing happened, no LLM call (the reference is NOT refreshed, so a
                                slow change can't creep in unnoticed).
       above                  -> LLM gets BACKGROUND + NOW -> list of objects not in the background.
                                added/removed = that list vs the previous one -> item_added /
                                item_removed events, new zone_state, this frame becomes the reference.
  If the LLM call fails or is blocked, nothing is updated (same picture isn't retried for
  LLM_RETRY_S), so a later frame retries against the same reference and no change is lost.

Runs on its own worker thread (fed by pipeline.py) so 3-6 s LLM calls never delay YOLO on the
frames behind them. One worker → zones are updated in frame order.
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

# --- Config (override in .env) ---
DIFF_KINDS = {"settled", "patrol"}                              # frames that may change zone state
DIFF_SIZE = (96, 72)                                            # crops compared at this size (4:3)
PIXEL_DELTA = int(os.getenv("ZONE_PIXEL_DELTA", 25))           # per-pixel change (0-255) that counts
ZONE_CHANGE_FRAC = float(os.getenv("ZONE_CHANGE_FRAC", 0.01))   # fraction of changed pixels → "changed"
# (measured on cam 2: quiet frames 0.000-0.002, a lighter removed 0.03 → 1% leaves margin for pens/pencils)
PERSON_SKIP_CONF = float(os.getenv("PERSON_SKIP_CONF", 0.6))    # YOLO person this sure over a zone → skip w/o LLM
ANY_ITEM = "anything"                                           # take-with entry: alert for ANY new object
DEFAULT_TAKE_WITH = [ANY_ITEM]
LLM_RETRY_S = float(os.getenv("ZONE_LLM_RETRY_S", 60))   # same picture after a blocked/failed LLM call → wait this long
# One confirmation look this long after each change, on a still frame, even if nothing moved since.
# The first frame after a change is often taken just as the hand leaves; and since the pixel gate only
# re-asks the LLM when the picture changes, a single wrong answer would otherwise stick forever. 0 = off.
CONFIRM_S = float(os.getenv("ZONE_CONFIRM_S", 10))
# "Camera moved → recalibrate" warning. Pixels alone can't tell a moved camera (0.54-0.92 different from the
# calibration) from big objects covering a close-up surface (chess set + controller: 0.59). So: the picture must
# be at least this different AND Claude's last MOVED_VOTES checks must all say the view itself changed (asked
# in the same call that lists objects). One vote isn't enough: on ambiguous frames Claude's answer flips.
STALE_CALIB_FRAC = float(os.getenv("ZONE_STALE_CALIB_FRAC", 0.4))
MOVED_VOTES = 2

# zone id → (crop, ts) of the last LLM call that came back blocked/failed. With a frame every 5 s, a hand
# resting on the desk (or a camera that's just covered) would otherwise cost an LLM call per frame.
_last_unusable = {}
_confirm_due = {}     # zone id → ts after which one confirmation LLM look is due
_calib_diff = {}      # zone id → latest pixel diff vs the calibration (for the stale-calibration warning)
_calib_cache = {}     # zone id → (calib frame id, calib crop), so the background isn't re-decoded per frame
_moved_votes = {}     # zone id → Claude's last MOVED_VOTES answers to "did the camera move?" (newest last)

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
    """True while any frame is queued OR mid-diff/LLM call (used by rules to wait for zones to settle)."""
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
            log.info(f"[zones] '{z['name']}' occluded by a person in frame {frame['id']} → baseline frozen")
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

        # Cheap gate: has the picture changed since the LLM last looked (the "checked" baseline)?
        base = get_baseline(z["id"]) or calib
        base_crop = crop_zone(Image.open(base["path"]).convert("RGB"), z)
        frac = diff_fraction(base_crop, crop)
        record_metric("zone_diff_frac", frac)
        confirming = False
        # Very different from the calibration but not enough "did it move?" answers yet (e.g. after a server
        # restart, nothing changing): ask Claude anyway, until MOVED_VOTES answers are in. Not while a
        # confirmation look is pending: that one will give the next answer.
        view_check = (_calib_diff[z["id"]] >= STALE_CALIB_FRAC and z["id"] not in _confirm_due
                      and len(_moved_votes.get(z["id"], [])) < MOVED_VOTES)
        if frac < ZONE_CHANGE_FRAC and view_check:
            confirming = True     # no extra confirmation look scheduled for this one
            log.info(f"[zones] '{z['name']}' {_calib_diff[z['id']]:.0%} different from the calibration "
                     f"→ asking Claude whether the camera moved")
        elif frac < ZONE_CHANGE_FRAC:
            due = _confirm_due.get(z["id"])
            if not (due and frame["ts"] >= due):
                # Unchanged → keep the SAME baseline (refreshing it every quiet frame would let a slow change
                # creep in unseen). Lighting drift eventually crosses the threshold → one LLM check → moves then.
                log.info(f"[zones] '{z['name']}' unchanged (diff {frac:.3f} < {ZONE_CHANGE_FRAC})")
                continue
            confirming = True
            log.info(f"[zones] '{z['name']}' CONFIRM: second look at a still frame after the last change")
        else:
            log.info(f"[zones] '{z['name']}' CHANGED (diff {frac:.3f}) vs frame {base['frame_id']} → LLM vs calibration")
        if _skip_llm_retry(z, crop):
            continue
        from server import llm
        state = get_zone_state(z["id"])
        known = state["items"] if state else []
        result = llm.new_objects(calib_crop, crop, known, z["name"], hints)
        if result is None or result["blocked"]:
            _last_unusable[z["id"]] = (crop, time.time())
            if result is None:
                log.warning(f"[zones] LLM failed for '{z['name']}' — will retry on a later frame")
            else:   # a hand/arm YOLO didn't catch is in the way → same as occluded
                log.info(f"[zones] '{z['name']}' blocked (Claude) in frame {frame['id']} → baseline frozen")
                record_metric("zone_occluded_llm", 1)
            continue
        _last_unusable.pop(z["id"], None)
        _note_moved_vote(z, result.get("moved", False))
        if confirming or CONFIRM_S <= 0:
            _confirm_due.pop(z["id"], None)
        else:
            _confirm_due[z["id"]] = frame["ts"] + CONFIRM_S

        # present = everything not in the calibrated background; added/removed = change vs last time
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
            rules.on_item_removed(z, item, frame, eid)   # alerts only while away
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
    """For the Home page camera cards: (latest diff vs calibration or None, camera moved?).
    Moved = picture very different from the calibration AND Claude's last MOVED_VOTES answers all say the
    view changed. Big objects covering the surface make the picture very different too, but Claude says no."""
    d = _calib_diff.get(zone_id)
    votes = _moved_votes.get(zone_id, [])
    return d, (d is not None and d >= STALE_CALIB_FRAC and len(votes) == MOVED_VOTES and all(votes))


def _skip_llm_retry(z, crop):
    """True if the LLM already said blocked/failed for (almost) this exact picture less than LLM_RETRY_S ago."""
    prev = _last_unusable.get(z["id"])
    if prev and time.time() - prev[1] < LLM_RETRY_S and diff_fraction(prev[0], crop) < ZONE_CHANGE_FRAC:
        log.info(f"[zones] '{z['name']}' same picture as the last blocked/failed LLM call → not asking again yet")
        return True
    return False


def _calibrate(z, frame, crop, hints=()):
    """No calibration yet (new zone, or Recalibrate pressed): this frame is the BACKGROUND.
    Everything visible now counts as background; later, anything not in it is reported as new.
    One LLM call only to make sure no hand/arm is in the picture (and to log what the background has)."""
    from server import llm
    if _skip_llm_retry(z, crop):
        return
    result = llm.list_zone_items(crop, z["name"], hints)
    if result is None or result["blocked"]:
        _last_unusable[z["id"]] = (crop, time.time())
        log.info(f"[zones] '{z['name']}' calibration {'blocked' if result else 'failed'} "
                 f"(frame {frame['id']}) → will retry on a later frame")
        return
    _last_unusable.pop(z["id"], None)
    db = get_db()
    db.execute("UPDATE zones SET calib_frame_id=? WHERE id=?", (frame["id"], z["id"]))
    db.commit()
    db.close()
    update_baseline(z["id"], frame["id"])
    update_zone_state(z["id"], [], frame["id"])   # nothing is "new" relative to itself
    _calib_diff[z["id"]] = 0.0
    _moved_votes.pop(z["id"], None)
    log.info(f"[zones] '{z['name']}' CALIBRATED on frame {frame['id']} (background has: {result['present'] or 'nothing'})")


def diff_fraction(a, b):
    """Fraction of pixels that changed between two crops of the same zone.

    Grayscale → DIFF_SIZE (96x72) → light blur (kills JPEG noise) → subtract each image's mean brightness
    (so auto-exposure / a lamp turning on doesn't count as change) → |a-b| > PIXEL_DELTA.
    """
    def prep(im):
        g = im.convert("L").resize(DIFF_SIZE, Image.BILINEAR).filter(ImageFilter.GaussianBlur(1))
        arr = np.asarray(g, dtype=np.float32)
        return arr - arr.mean()
    return float(np.mean(np.abs(prep(a) - prep(b)) > PIXEL_DELTA))


# ------------------------------------------------------------------ helpers
def get_zones_for_cam(cam_id, preset=0):
    """Zones of a camera/preset view; creates the full-frame zone on first use."""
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
    """At startup: every camera has its full-frame zone (so the Home page can name them)."""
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
    """Does a YOLO box (pixels) overlap a zone (normalized)?"""
    zx1, zy1 = zone['x'] * image_width, zone['y'] * image_height
    zx2, zy2 = (zone['x'] + zone['w']) * image_width, (zone['y'] + zone['h']) * image_height
    px1, py1, px2, py2 = det['bbox']
    return px1 < zx2 and px2 > zx1 and py1 < zy2 and py2 > zy1


def is_zone_occluded(zone, yolo_detections, image_width, image_height):
    """True if any YOLO person box overlaps this zone."""
    return any(d['class'] == 'person' and _overlaps(zone, d, image_width, image_height)
               for d in yolo_detections)


def get_calibration(zone):
    """The zone's calibrated background frame: {"frame_id", "path"} or None."""
    if not zone.get("calib_frame_id"):
        return None
    db = get_db()
    row = db.execute("SELECT id AS frame_id, path FROM frames WHERE id=?", (zone["calib_frame_id"],)).fetchone()
    db.close()
    return dict(row) if row else None


def get_baseline(zone_id):
    """The clean baseline frame for a zone: {"frame_id", "path"} or None."""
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
    """Latest zone state: {"items": [...], "ts", "frame_id"} or None."""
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
    """Forget the calibrated background (one zone or all). The next clean frame becomes the new
    background: clear the surface first, everything visible then counts as background."""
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
