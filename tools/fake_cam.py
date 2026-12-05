# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
"""Simulated camera node. Speaks the exact same HTTP protocol as the ESP32 firmware, so the
server can be built and tested before (or without) hardware.

Sources:   --webcam 0          laptop webcam via OpenCV
           --folder imgs/      loop over JPEGs in a folder
Modes:     --mode periodic     POST every --interval s as kind=snap (same as M1 firmware)
           --mode change       same IDLE -> MOTION -> SETTLING state machine as the M4 firmware
                               (start / during <=1fps / settled), on an 80x60 grayscale diff

Examples:
  python tools/fake_cam.py --server http://localhost:8000 --cam 3 --webcam 0 --mode change
  python tools/fake_cam.py --cam 2 --folder samples/ --interval 2
"""
import argparse
import glob
import itertools
import time

import cv2
import numpy as np
import requests

# Same defaults as firmware config.h — keep in sync
PIXEL_DELTA = 25      # per-pixel abs diff (0..255) to count as "changed"
CHANGE_FRAC = 0.07    # fraction of changed pixels => motion
SETTLE_S = 2.0        # quiet this long => settled
DURING_MIN_S = 1.0    # at most 1 fps "during" frames


def frames_from(args):
    if args.folder:
        paths = sorted(glob.glob(f"{args.folder}/*.jpg") + glob.glob(f"{args.folder}/*.jpeg"))
        if not paths:
            raise SystemExit(f"no jpgs in {args.folder}")
        for p in itertools.cycle(paths):
            yield cv2.imread(p)
    else:
        cap = cv2.VideoCapture(args.webcam)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        while True:
            ok, img = cap.read()
            if not ok:
                raise SystemExit("webcam read failed")
            yield img


def small_gray(img):
    g = cv2.cvtColor(cv2.resize(img, (80, 60), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    return cv2.GaussianBlur(g, (3, 3), 0)


class Cam:
    def __init__(self, args):
        self.args = args
        self.url = args.server.rstrip("/") + "/api/frame"
        self.seq = 0
        self.captured = 0
        self.sent = 0

    def post(self, img, kind):
        ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
        self.seq += 1
        self.sent += 1
        headers = {
            "Content-Type": "image/jpeg",
            "X-Cam-Id": str(self.args.cam),
            "X-Kind": kind,
            "X-Seq": str(self.seq),
            "X-Captured": str(self.captured),
            "X-Sent": str(self.sent),
        }
        try:
            r = requests.post(self.url, data=jpg.tobytes(), headers=headers, timeout=5)
            print(f"{time.strftime('%H:%M:%S')} {kind:8s} seq={self.seq} -> {r.status_code} {r.text.strip()}", flush=True)
        except requests.RequestException as e:
            print(f"{time.strftime('%H:%M:%S')} POST failed: {e}", flush=True)


def run_periodic(cam, args):
    for img in frames_from(args):
        cam.captured += 1
        cam.post(img, "snap")
        time.sleep(args.interval)


def run_change(cam, args):
    state, prev, last_change, last_during = "IDLE", None, 0.0, 0.0
    for img in frames_from(args):
        cam.captured += 1
        now = time.time()
        g = small_gray(img)
        frac = 0.0 if prev is None else float(np.mean(cv2.absdiff(g, prev) > PIXEL_DELTA))
        prev = g
        moving = frac > CHANGE_FRAC
        if state == "IDLE" and moving:
            state, last_change, last_during = "MOTION", now, now
            cam.post(img, "start")
        elif state in ("MOTION", "SETTLING"):
            if moving:
                state, last_change = "MOTION", now
                if now - last_during >= DURING_MIN_S:
                    last_during = now
                    cam.post(img, "during")
            else:
                state = "SETTLING"
                if now - last_change >= SETTLE_S:
                    state = "IDLE"
                    cam.post(img, "settled")
        time.sleep(0.1)  # ~10 fps capture, like the ESP32 loop


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default="http://localhost:8000")
    ap.add_argument("--cam", type=int, default=3)
    ap.add_argument("--webcam", type=int, default=0)
    ap.add_argument("--folder")
    ap.add_argument("--mode", choices=["periodic", "change"], default="periodic")
    ap.add_argument("--interval", type=float, default=2.0)
    a = ap.parse_args()
    c = Cam(a)
    (run_change if a.mode == "change" else run_periodic)(c, a)
