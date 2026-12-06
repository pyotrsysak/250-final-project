# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Zones: crops, clean baselines, occlusion handling, and item diffs (CLAUDE.md §6.4).

ONE ZONE PER CAMERA = THE WHOLE FRAME. The OV3660 images are low quality, so each camera sits right
next to the surface it watches (desk, nightstand, door tray) and the whole frame is the area of
interest. Each camera (and each patrol preset of cam 1) gets one full-frame zone, created
automatically; the user only names it ("desk") and ticks its take-with items on the Setup page.
The zone table/logic stays general, so drawn sub-zones would still work.

For every `settled` (or `patrol`) frame, after YOLO, each zone of that camera/preset goes through:

  1. Occluded?  A *confident* YOLO person box (≥ PERSON_SKIP_CONF) overlaps the zone → skip, no LLM
                call. The baseline stays frozen; we never diff against a frame where someone's
                arm/body is in the way. Weaker YOLO guesses (any class) inside the zone are only
                passed to the LLM as "grain of salt" hints, and the LLM reports "blocked" itself
                (it's much better at hands seen from above than YOLO).
  2. No baseline yet → this clean frame becomes the baseline, and the LLM takes a first inventory.
  3. Cheap pixel diff (zone crop vs clean-baseline crop, 64x64 grayscale, brightness-normalized).
       below ZONE_CHANGE_FRAC → nothing happened; baseline is refreshed so slow lighting drift
                                doesn't accumulate.
       above                  → something changed → vision LLM gets BEFORE + AFTER crops →
                                item_added / item_removed events, new zone_state, new baseline.
  If the LLM call fails, nothing is updated, so the next settled frame retries against the same
  clean baseline (we never lose a change).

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
DIFF_SIZE = (64, 64)                                            # zone crops compared at this size
PIXEL_DELTA = int(os.getenv("ZONE_PIXEL_DELTA", 25))           # per-pixel change (0-255) that counts
ZONE_CHANGE_FRAC = float(os.getenv("ZONE_CHANGE_FRAC", 0.03))   # fraction of changed pixels → "changed"
PERSON_SKIP_CONF = float(os.getenv("PERSON_SKIP_CONF", 0.6))    # YOLO person this sure over a zone → skip w/o LLM
DEFAULT_TAKE_WITH = ["keys", "wallet", "airpods case", "charger"]
LLM_RETRY_S = float(os.getenv("ZONE_LLM_RETRY_S", 60))   # same picture after a blocked/failed LLM call → wait this long

# zone id → (crop, ts) of the last LLM call that came back blocked/failed. With a frame every 5 s, a hand
# resting on the desk (or a camera that's just covered) would otherwise cost an LLM call per frame.
_last_unusable = {}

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
        base = get_baseline(z["id"])
        hints = [f"{d['class']} {d['confidence']:.2f}" for d in guesses if _overlaps(z, d, W, H)]

        if base is None:
            _first_baseline(z, frame, crop, hints)
            continue

        base_crop = crop_zone(Image.open(base["path"]).convert("RGB"), z)
        frac = diff_fraction(base_crop, crop)
        record_metric("zone_diff_frac", frac)

        if frac < ZONE_CHANGE_FRAC:
            # Unchanged → keep the SAME baseline. Refreshing it on every quiet frame would let a slow
            # change creep in a little per frame and never be seen. Lighting drift eventually crosses
            # the threshold → one LLM check → "nothing added/removed" → baseline moves then.
            log.info(f"[zones] '{z['name']}' unchanged (diff {frac:.3f} < {ZONE_CHANGE_FRAC})")
            continue

        log.info(f"[zones] '{z['name']}' CHANGED (diff {frac:.3f}) vs baseline frame {base['frame_id']} → LLM")
        from server import llm
        state = get_zone_state(z["id"])
        known = state["items"] if state else []
        if _skip_llm_retry(z, crop):
            continue
        result = llm.compare_zone_crops(base_crop, crop, known, z["name"], hints)
        if result is None or result["blocked"]:
            _last_unusable[z["id"]] = (crop, time.time())
        else:
            _last_unusable.pop(z["id"], None)
        if result is None:
            log.warning(f"[zones] LLM failed for '{z['name']}' — keeping old baseline, will retry next settled frame")
            continue
        if result["blocked"]:
            # A hand/arm YOLO didn't catch is over the zone → same as occluded: baseline stays frozen
            log.info(f"[zones] '{z['name']}' blocked (Claude) in frame {frame['id']} → baseline frozen")
            record_metric("zone_occluded_llm", 1)
            continue

        from server import rules
        for item in result["added"]:
            rules.log_event("item_added", zone_id=z["id"], item=item, frame_id=frame["id"],
                            details={"zone": z["name"], "diff": round(frac, 3)})
        for item in result["removed"]:
            eid = rules.log_event("item_removed", zone_id=z["id"], item=item, frame_id=frame["id"],
                                  details={"zone": z["name"], "diff": round(frac, 3)})
            rules.on_item_removed(z, item, frame, eid)   # alerts only while away
        update_zone_state(z["id"], result["present"], frame["id"])
        update_baseline(z["id"], frame["id"])


def _skip_llm_retry(z, crop):
    """True if the LLM already said blocked/failed for (almost) this exact picture less than LLM_RETRY_S ago."""
    prev = _last_unusable.get(z["id"])
    if prev and time.time() - prev[1] < LLM_RETRY_S and diff_fraction(prev[0], crop) < ZONE_CHANGE_FRAC:
        log.info(f"[zones] '{z['name']}' same picture as the last blocked/failed LLM call → not asking again yet")
        return True
    return False


def _first_baseline(z, frame, crop, hints=()):
    """New zone (or after /recalibrate): this clean frame becomes the baseline + first inventory.
    If the LLM fails or says the zone is blocked, no baseline is set → retried on the next settled frame."""
    from server import llm
    if _skip_llm_retry(z, crop):
        return
    result = llm.list_zone_items(crop, z["name"], hints)
    if result is None or result["blocked"]:
        _last_unusable[z["id"]] = (crop, time.time())
        log.info(f"[zones] '{z['name']}' first inventory {'blocked' if result else 'failed'} "
                 f"(frame {frame['id']}) → will retry on the next settled frame")
        return
    _last_unusable.pop(z["id"], None)
    update_baseline(z["id"], frame["id"])
    update_zone_state(z["id"], result["present"], frame["id"])
    log.info(f"[zones] '{z['name']}' baseline set (frame {frame['id']}), inventory: {result['present']}")


def diff_fraction(a, b):
    """Fraction of pixels that changed between two crops of the same zone.

    Grayscale → 64x64 → light blur (kills JPEG noise) → subtract each image's mean brightness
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
    """At startup: every camera has its full-frame zone (so the Setup page can name them)."""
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
    """Forget baselines (one zone or all). The next clean settled frame becomes the new baseline."""
    db = get_db()
    if zone_id is None:
        n = db.execute("DELETE FROM baselines").rowcount
    else:
        n = db.execute("DELETE FROM baselines WHERE zone_id=?", (zone_id,)).rowcount
    db.commit()
    db.close()
    log.info(f"[zones] Recalibrate: cleared {n} baseline(s)")
    return n
