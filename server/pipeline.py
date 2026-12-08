# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Frame processing pipeline.

/api/frame saves the JPEG and adds a frames row, then calls submit(). One background thread runs
YOLO and then hands the frame to zones and rules, so the camera's HTTP POST returns in a few ms
instead of waiting on inference. We use a single worker because we don't want three YOLO runs at
once on a laptop CPU, and it keeps frames in the order they arrived.

If the queue backs up (like all 3 cameras sending motion frames at 1 fps), we skip YOLO on "during"
frames. The other kinds always get processed since the zone and rules logic depends on them.
"""

import json
import queue
import threading
import time
import logging

from server.db import get_db, record_metric

log = logging.getLogger(__name__)

MAX_BACKLOG_FOR_DURING = 4     # skip YOLO on "during" frames once this many are queued

_q = queue.Queue()
_worker = None

# Lets other threads like Telegram /snap wait for the next processed frame from a camera.
_frame_cond = threading.Condition()
_latest_processed = {}         # latest processed frame per (cam_id, preset)


def submit(frame):
    """frame is a dict with id, cam_id, preset, kind, path and ts."""
    _q.put(frame)


def start():
    global _worker
    if _worker is not None:
        return
    _worker = threading.Thread(target=_run, name="pipeline", daemon=True)
    _worker.start()


def wait_for_frame(cam_id, after_ts, preset=None, timeout=10.0):
    """Wait until cam_id (or one of its patrol presets) has a processed frame newer than after_ts.
    Returns {"frame_id", "path", "kind", "ts", "preset", "yolo"}, or None on timeout."""
    deadline = time.time() + timeout
    with _frame_cond:
        while True:
            for (cid, p), f in _latest_processed.items():
                if cid == int(cam_id) and (preset is None or p == int(preset)) and f["ts"] > after_ts:
                    return f
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            _frame_cond.wait(remaining)


def queue_depth():
    return _q.qsize()


def busy():
    """True while a frame is queued or still being processed. unfinished_tasks only drops at task_done."""
    return _q.unfinished_tasks > 0


def _run():
    from server import detect
    try:
        detect.warmup()
    except Exception as e:
        log.error(f"[pipeline] YOLO warmup failed ({e}); frames will be stored without detections")

    log.info("[pipeline] Worker ready")
    while True:
        frame = _q.get()
        try:
            _process(frame)
        except Exception as e:
            log.exception(f"[pipeline] Error processing frame {frame.get('id')}: {e}")
        finally:
            _q.task_done()


def _process(frame):
    from server import detect, rules

    frame_id, cam_id, kind = frame["id"], frame["cam_id"], frame["kind"]
    lag_ms = (time.time() - frame["ts"]) * 1000

    if kind == "during" and _q.qsize() >= MAX_BACKLOG_FOR_DURING:
        log.info(f"[pipeline] Backlog {_q.qsize()}, skipping YOLO on during frame {frame_id}")
        yolo = {"skipped": "backlog", "detections": [], "person_present": False}
    else:
        try:
            yolo = detect.run_yolo(frame["path"])
        except Exception as e:
            log.error(f"[pipeline] YOLO failed on frame {frame_id}: {e}")
            yolo = {"error": str(e), "detections": [], "person_present": False}

    db = get_db()
    db.execute("UPDATE frames SET person_present=?, yolo_json=? WHERE id=?",
               (1 if yolo.get("person_present") else 0, json.dumps(yolo), frame_id))
    if "inference_ms" in yolo:
        record_metric("yolo_ms", yolo["inference_ms"], db=db)
    record_metric("pipeline_lag_ms", lag_ms, db=db)
    db.commit()
    db.close()

    # Zones run on their own thread since the Claude calls are slow
    from server import zones
    zones.submit(frame, yolo)
    # Rules update each camera's presence and check for intrusion while away
    rules.on_frame(frame, yolo)

    with _frame_cond:
        _latest_processed[(cam_id, frame["preset"])] = {
            "frame_id": frame_id, "path": frame["path"], "kind": kind,
            "ts": frame["ts"], "preset": frame["preset"], "yolo": yolo,
        }
        _frame_cond.notify_all()
