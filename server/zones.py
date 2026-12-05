# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Zone management: cropping, baseline tracking, occlusion checks."""

import json
import logging
from PIL import Image
from server.db import get_db

log = logging.getLogger(__name__)


def get_zones_for_cam(cam_id, preset=0):
    """Return all zones for a camera/preset."""
    db = get_db()
    rows = db.execute(
        "SELECT * FROM zones WHERE cam_id=? AND preset=?", (cam_id, preset)
    ).fetchall()
    db.close()
    return [dict(r) for r in rows]


def crop_zone(image_path, zone):
    """Crop a zone from an image using normalized coords. Returns PIL Image."""
    img = Image.open(image_path)
    w, h = img.size
    x1 = int(zone['x'] * w)
    y1 = int(zone['y'] * h)
    x2 = int((zone['x'] + zone['w']) * w)
    y2 = int((zone['y'] + zone['h']) * h)
    return img.crop((x1, y1, x2, y2))


def is_zone_occluded(zone, yolo_detections, image_width, image_height):
    """Check if a person bounding box overlaps this zone."""
    zx1 = zone['x'] * image_width
    zy1 = zone['y'] * image_height
    zx2 = (zone['x'] + zone['w']) * image_width
    zy2 = (zone['y'] + zone['h']) * image_height

    for det in yolo_detections:
        if det['class'] != 'person':
            continue
        px1, py1, px2, py2 = det['bbox']
        # Check overlap
        if px1 < zx2 and px2 > zx1 and py1 < zy2 and py2 > zy1:
            return True
    return False


def get_baseline(zone_id):
    """Get the clean baseline frame_id and path for a zone."""
    db = get_db()
    row = db.execute(
        "SELECT b.frame_id, f.path FROM baselines b JOIN frames f ON b.frame_id=f.id WHERE b.zone_id=?",
        (zone_id,)
    ).fetchone()
    db.close()
    if row:
        return dict(row)
    return None


def update_baseline(zone_id, frame_id):
    """Set a new clean baseline for a zone."""
    import time
    db = get_db()
    db.execute(
        "INSERT OR REPLACE INTO baselines (zone_id, frame_id, ts) VALUES (?, ?, ?)",
        (zone_id, frame_id, time.time())
    )
    db.commit()
    db.close()
    log.info(f"[zones] Updated baseline for zone {zone_id} to frame {frame_id}")


def update_zone_state(zone_id, items, frame_id):
    """Record the current items in a zone."""
    import time
    db = get_db()
    db.execute(
        "INSERT INTO zone_states (zone_id, ts, items, frame_id) VALUES (?, ?, ?, ?)",
        (zone_id, time.time(), json.dumps(items), frame_id)
    )
    db.commit()
    db.close()


def get_zone_state(zone_id):
    """Get the latest zone state (items list)."""
    db = get_db()
    row = db.execute(
        "SELECT * FROM zone_states WHERE zone_id=? ORDER BY ts DESC LIMIT 1",
        (zone_id,)
    ).fetchone()
    db.close()
    if row:
        result = dict(row)
        result['items'] = json.loads(result['items'])
        return result
    return None
