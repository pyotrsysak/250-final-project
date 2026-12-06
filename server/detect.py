# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""YOLOv8n wrapper (pretrained COCO, no training).

Used for two things:
  1. Is a person in the frame? (drives occlusion handling + departure/intrusion rules)
  2. Which COCO objects are visible? (cell phone, laptop, backpack, bottle, cup, book, ...)
Small items not in COCO (keys, wallet, AirPods) are handled by the vision LLM in llm.py.
"""

import os
import time
import logging

log = logging.getLogger(__name__)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))

# --- Config (override in .env) ---
MODEL_PATH = os.getenv('YOLO_MODEL', os.path.join(ROOT, 'yolov8n.pt'))  # auto-downloads on first run
CONF_THRESH = float(os.getenv('YOLO_CONF', 0.35))     # drop low-confidence boxes
DEVICE = os.getenv('YOLO_DEVICE', 'cpu')              # 'cpu' is safest on macOS; 'mps' may be faster
IMG_SIZE = int(os.getenv('YOLO_IMGSZ', 640))

_model = None


def _load_model():
    global _model
    if _model is None:
        from ultralytics import YOLO
        t0 = time.time()
        _model = YOLO(MODEL_PATH)
        log.info(f"[detect] YOLOv8n loaded from {MODEL_PATH} in {(time.time() - t0) * 1000:.0f}ms "
                 f"(device={DEVICE}, conf={CONF_THRESH})")
    return _model


def warmup():
    """Load the model and run one dummy inference so the first real frame isn't slow."""
    import numpy as np
    model = _load_model()
    t0 = time.time()
    model(np.zeros((480, 640, 3), dtype=np.uint8), verbose=False, device=DEVICE, imgsz=IMG_SIZE)
    log.info(f"[detect] Warmup done in {(time.time() - t0) * 1000:.0f}ms")


def run_yolo(image_path):
    """Run YOLOv8n on an image file.

    Returns:
        {
            "person_present": bool,
            "detections": [{"class": str, "confidence": float,
                            "bbox": [x1,y1,x2,y2] (pixels), "bbox_n": [x1,y1,x2,y2] (0-1)}],
            "img_w": int, "img_h": int,
            "inference_ms": float
        }
    """
    model = _load_model()
    t0 = time.time()
    results = model(image_path, verbose=False, conf=CONF_THRESH, device=DEVICE, imgsz=IMG_SIZE)
    inference_ms = (time.time() - t0) * 1000

    detections = []
    person_present = False
    img_h, img_w = 0, 0

    for r in results:
        img_h, img_w = r.orig_shape
        for box in r.boxes:
            cls_name = r.names[int(box.cls[0])]
            x1, y1, x2, y2 = box.xyxy[0].tolist()
            detections.append({
                "class": cls_name,
                "confidence": round(float(box.conf[0]), 3),
                "bbox": [round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)],
                "bbox_n": [round(x1 / img_w, 4), round(y1 / img_h, 4),
                           round(x2 / img_w, 4), round(y2 / img_h, 4)],
            })
            if cls_name == "person":
                person_present = True

    summary = ", ".join(f"{d['class']}({d['confidence']:.2f})" for d in detections) or "nothing"
    log.info(f"[detect] {inference_ms:.0f}ms person={person_present} → {summary}")
    return {
        "person_present": person_present,
        "detections": detections,
        "img_w": img_w,
        "img_h": img_h,
        "inference_ms": round(inference_ms, 1),
    }
