# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
"""Fake camera node for testing. It uses the same HTTP and MQTT protocol as the ESP32 firmware, so we
could build and test the server before the hardware worked, or without it.

Images come from the laptop webcam by default (--webcam N picks which one), a folder of images
(--folder), or a generated test pattern (--test-pattern).
--mode periodic posts a frame every --interval seconds with X-Kind set to --kind (settled by default).
--mode change runs the same IDLE, MOTION, SETTLING state machine as the firmware on an 80x60 grayscale
diff, and sends start, during (at most 1 fps) and settled frames.
Over MQTT it listens on home/cam/{id}/cmd and answers {"snap":true} with a snap frame right away (for
Telegram /snap). It also publishes home/cam/{id}/status every 10 s like the firmware.

Examples:
  python tools/fake_cam.py --cam 3 --mode change                 # webcam with motion/settle detection
  python tools/fake_cam.py --cam 2 --folder samples/ --interval 2
  python tools/fake_cam.py --cam 2 --test-pattern --single       # one frame, no camera
  python tools/fake_cam.py --cam 2 --interval 3600               # idle, only sends when /snap asks
"""

import argparse
import glob
import itertools
import json
import os
import threading
import time

import cv2
import numpy as np
import requests

try:
    import paho.mqtt.client as mqtt
    HAS_MQTT = True
except ImportError:
    HAS_MQTT = False

MQTT_BROKER = os.getenv('MQTT_BROKER', 'localhost')
MQTT_PORT = int(os.getenv('MQTT_PORT', 1883))

# Same defaults as the firmware's config.h, so keep them in sync
PIXEL_DELTA = 25      # a pixel counts as changed if its abs diff (0-255) is above this
CHANGE_FRAC = 0.07    # motion if more than this fraction of pixels changed
SETTLE_S = 2.0        # settled after this many seconds without motion
DURING_MIN_S = 1.0    # send "during" frames at most once a second


# ---------------------------------------------------------------- image sources (BGR numpy)
def test_pattern():
    while True:
        img = np.full((480, 640, 3), (60, 30, 30), np.uint8)
        for x in range(0, 640, 80):
            cv2.line(img, (x, 0), (x, 480), (80, 50, 50), 1)
        for y in range(0, 480, 60):
            cv2.line(img, (0, y), (640, y), (80, 50, 50), 1)
        cv2.rectangle(img, (200, 150), (440, 330), (96, 69, 233), 2)
        cv2.putText(img, f"FAKE CAM {time.strftime('%H:%M:%S')}", (215, 245),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, (96, 69, 233), 2)
        yield img


def frames_from(args):
    if args.test_pattern:
        yield from test_pattern()
    elif args.folder:
        paths = sorted(glob.glob(f"{args.folder}/*.jpg") + glob.glob(f"{args.folder}/*.jpeg")
                       + glob.glob(f"{args.folder}/*.png"))
        if not paths:
            raise SystemExit(f"no images in {args.folder}")
        print(f"[fake_cam] Found {len(paths)} images in {args.folder}")
        for p in itertools.cycle(paths):
            yield cv2.imread(p)
    else:
        cap = cv2.VideoCapture(args.webcam)
        if not cap.isOpened():
            raise SystemExit("Could not open webcam (macOS: allow camera access for your terminal app), "
                             "or use --folder / --test-pattern.")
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


# ---------------------------------------------------------------- camera node
class Cam:
    def __init__(self, args):
        self.args = args
        self.url = args.server.rstrip("/") + "/api/frame"
        self.seq = 0
        self.captured = 0
        self.sent = 0
        self.t_start = time.time()
        self.snap_requested = threading.Event()
        self.mqtt = None

    def post(self, img, kind):
        ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
        self.seq += 1
        headers = {
            "Content-Type": "image/jpeg",
            "X-Cam-Id": str(self.args.cam),
            "X-Kind": kind,
            "X-Seq": str(self.seq),
            "X-Captured": str(self.captured),
            "X-Sent": str(self.sent + 1),
        }
        try:
            r = requests.post(self.url, data=jpg.tobytes(), headers=headers, timeout=5)
            if r.ok:
                self.sent += 1
            print(f"{time.strftime('%H:%M:%S')} {kind:8s} seq={self.seq} -> {r.status_code} {r.text.strip()}",
                  flush=True)
        except requests.RequestException as e:
            print(f"{time.strftime('%H:%M:%S')} POST failed: {e}", flush=True)

    # --- MQTT: take commands in and send a status heartbeat out, like the firmware
    def start_mqtt(self):
        if not HAS_MQTT or self.args.no_mqtt:
            return
        cmd_topic = f"home/cam/{self.args.cam}/cmd"

        def on_connect(client, userdata, flags, reason_code, properties=None):
            client.subscribe(cmd_topic)
            print(f"[fake_cam] Listening for commands on {cmd_topic}", flush=True)

        def on_message(client, userdata, msg):
            try:
                cmd = json.loads(msg.payload.decode())
            except ValueError:
                print(f"[fake_cam] Ignoring non-JSON command: {msg.payload!r}")
                return
            print(f"[fake_cam] Command: {cmd}", flush=True)
            if cmd.get("snap"):
                self.snap_requested.set()
            # goto, patrol, recalibrate and threshold don't do anything on a fake camera

        try:
            c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
            c.on_connect, c.on_message = on_connect, on_message
            c.connect(MQTT_BROKER, MQTT_PORT, keepalive=60)
            c.loop_start()
            self.mqtt = c
            print(f"[fake_cam] MQTT connected to {MQTT_BROKER}:{MQTT_PORT}", flush=True)
        except Exception as e:
            print(f"[fake_cam] MQTT not available ({e}), continuing without it.")
            return

        def heartbeat():
            while True:
                status = {"uptime": int(time.time() - self.t_start), "rssi": -45,  # fake strong signal
                          "captured": self.captured, "sent": self.sent, "heap": 200000}
                c.publish(f"home/cam/{self.args.cam}/status", json.dumps(status))
                time.sleep(10)
        threading.Thread(target=heartbeat, daemon=True).start()


# ---------------------------------------------------------------- modes
def run_periodic(cam, args):
    for img in frames_from(args):
        cam.captured += 1
        kind = "snap" if cam.snap_requested.is_set() else args.kind
        cam.snap_requested.clear()
        cam.post(img, kind)
        if args.single:
            return
        cam.snap_requested.wait(args.interval)   # sleep, but wake up right away if a snap command comes in


def run_change(cam, args):
    state, prev, last_change, last_during = "IDLE", None, 0.0, 0.0
    for img in frames_from(args):
        cam.captured += 1
        now = time.time()
        if cam.snap_requested.is_set():
            cam.snap_requested.clear()
            cam.post(img, "snap")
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
        time.sleep(0.1)  # about 10 fps capture, like the ESP32 loop


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Fake camera node for testing")
    ap.add_argument("--server", default=os.getenv('FAKE_CAM_SERVER', "http://localhost:8000"))
    ap.add_argument("--cam", "--cam-id", dest="cam", type=int, default=3, help="camera id 1-3")
    ap.add_argument("--webcam", type=int, default=0, help="OpenCV webcam index")
    ap.add_argument("--folder", help="folder of images to loop over")
    ap.add_argument("--test-pattern", action="store_true", help="generated image, no camera needed")
    ap.add_argument("--mode", choices=["periodic", "change"], default="periodic")
    ap.add_argument("--interval", type=float, default=2.0, help="periodic mode: seconds between frames")
    ap.add_argument("--kind", default="settled", help="periodic mode: X-Kind to send")
    ap.add_argument("--single", action="store_true", help="periodic mode: send one frame and exit")
    ap.add_argument("--no-mqtt", action="store_true")
    a = ap.parse_args()

    c = Cam(a)
    c.start_mqtt()
    print(f"[fake_cam] cam={a.cam} mode={a.mode} sending to {c.url}", flush=True)
    try:
        (run_change if a.mode == "change" else run_periodic)(c, a)
    except KeyboardInterrupt:
        print(f"\n[fake_cam] Stopped. Sent {c.sent}/{c.captured} frames.")
