# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

import time
import logging

log = logging.getLogger(__name__)

_model = None


def _load_model():
    global _model
    if _model is None:
        from ultralytics import YOLO
        _model = YOLO('yolov8n.pt')
        log.info("[detect] YOLOv8n loaded")
    return _model


def run_yolo(image_path):
    """Run YOLOv8n on an image. Returns dict with detections and timing.

    Returns:
        {
            "person_present": bool,
            "detections": [{"class": str, "confidence": float, "bbox": [x1,y1,x2,y2]}],
            "inference_ms": float
        }
    """
    model = _load_model()
    t0 = time.time()
    results = model(image_path, verbose=False)
    inference_ms = (time.time() - t0) * 1000

    detections = []
    person_present = False

    for r in results:
        for box in r.boxes:
            cls_id = int(box.cls[0])
            cls_name = r.names[cls_id]
            conf = float(box.conf[0])
            bbox = box.xyxy[0].tolist()
            detections.append({
                "class": cls_name,
                "confidence": round(conf, 3),
                "bbox": [round(v, 1) for v in bbox],
            })
            if cls_name == "person":
                person_present = True

    log.info(f"[detect] {len(detections)} objects, person={person_present}, {inference_ms:.0f}ms")
    return {
        "person_present": person_present,
        "detections": detections,
        "inference_ms": round(inference_ms, 1),
    }
