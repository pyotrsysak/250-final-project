# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Fake camera node — simulates an ESP32-S3-CAM for server testing.

Usage:
    python tools/fake_cam.py                    # webcam mode, cam_id=1
    python tools/fake_cam.py --cam-id 2         # webcam as cam 2
    python tools/fake_cam.py --folder test_imgs  # post images from a folder
    python tools/fake_cam.py --single            # capture and send one frame, then exit
    python tools/fake_cam.py --interval 3600     # idle; only sends when /snap asks (MQTT)

Posts JPEGs to the server using the same HTTP protocol as the real cameras.
Optionally publishes MQTT status messages.
"""

import argparse
import io
import os
import sys
import time
import glob
import json
import requests

# MQTT is optional — don't crash if paho isn't installed or broker is down
try:
    import paho.mqtt.client as mqtt
    HAS_MQTT = True
except ImportError:
    HAS_MQTT = False

SERVER_URL = os.getenv('FAKE_CAM_SERVER', 'http://localhost:8000')
MQTT_BROKER = os.getenv('MQTT_BROKER', 'localhost')
MQTT_PORT = int(os.getenv('MQTT_PORT', 1883))


def capture_webcam_frame():
    """Capture a single JPEG frame from the laptop webcam."""
    try:
        import cv2
    except ImportError:
        print("ERROR: opencv-python not installed. Run: pip install opencv-python")
        print("Or use --folder mode with existing images.")
        sys.exit(1)

    cap = cv2.VideoCapture(0)
    if not cap.isOpened():
        print("ERROR: Could not open webcam.")
        sys.exit(1)

    ret, frame = cap.read()
    cap.release()

    if not ret:
        print("ERROR: Could not read frame from webcam.")
        sys.exit(1)

    _, jpeg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return jpeg.tobytes()


def load_images_from_folder(folder):
    """Yield JPEG bytes from all images in a folder, looping."""
    patterns = ['*.jpg', '*.jpeg', '*.png']
    files = []
    for p in patterns:
        files.extend(sorted(glob.glob(os.path.join(folder, p))))
    if not files:
        print(f"ERROR: No images found in {folder}")
        sys.exit(1)
    print(f"[fake_cam] Found {len(files)} images in {folder}")
    while True:
        for f in files:
            with open(f, 'rb') as fh:
                yield fh.read()


def generate_test_jpeg():
    """Generate a simple test JPEG (colored rectangle) without needing a webcam or image files."""
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new('RGB', (640, 480), color=(30, 30, 60))
    draw = ImageDraw.Draw(img)
    # Draw a grid and timestamp
    for x in range(0, 640, 80):
        draw.line([(x, 0), (x, 480)], fill=(50, 50, 80))
    for y in range(0, 480, 60):
        draw.line([(0, y), (640, y)], fill=(50, 50, 80))
    ts = time.strftime('%H:%M:%S')
    draw.text((240, 220), f"FAKE CAM {ts}", fill=(233, 69, 96))
    draw.rectangle([200, 150, 440, 330], outline=(233, 69, 96), width=2)

    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=85)
    return buf.getvalue()


def post_frame(jpeg_bytes, cam_id, kind, seq, captured, sent, preset=0):
    """POST a JPEG frame to the server."""
    headers = {
        'Content-Type': 'image/jpeg',
        'X-Cam-Id': str(cam_id),
        'X-Kind': kind,
        'X-Preset': str(preset),
        'X-Seq': str(seq),
        'X-Captured': str(captured),
        'X-Sent': str(sent),
    }
    url = f"{SERVER_URL}/api/frame"
    try:
        resp = requests.post(url, data=jpeg_bytes, headers=headers, timeout=10)
        if resp.ok:
            data = resp.json()
            print(f"[fake_cam] Posted frame #{seq} → {data.get('filename', '?')}")
        else:
            print(f"[fake_cam] Server error: {resp.status_code} {resp.text[:200]}")
        return resp.ok
    except requests.ConnectionError:
        print(f"[fake_cam] Cannot connect to {url}. Is the server running?")
        return False
    except Exception as e:
        print(f"[fake_cam] Error: {e}")
        return False


def publish_status(mqtt_client, cam_id, captured, sent, uptime):
    """Publish a status message via MQTT."""
    if mqtt_client is None:
        return
    payload = {
        "uptime": int(uptime),
        "rssi": -45,  # fake strong signal
        "captured": captured,
        "sent": sent,
        "heap": 200000,
    }
    topic = f"home/cam/{cam_id}/status"
    try:
        mqtt_client.publish(topic, json.dumps(payload))
    except Exception:
        pass


def main():
    global SERVER_URL
    parser = argparse.ArgumentParser(description='Fake camera node for testing')
    parser.add_argument('--cam-id', type=int, default=1, help='Camera ID (1, 2, or 3)')
    parser.add_argument('--server', type=str, default=SERVER_URL, help='Server URL')
    parser.add_argument('--folder', type=str, help='Folder of images to send (loops)')
    parser.add_argument('--interval', type=float, default=2.0, help='Seconds between frames')
    parser.add_argument('--kind', type=str, default='settled', help='Frame kind (start/during/settled/snap)')
    parser.add_argument('--single', action='store_true', help='Send one frame and exit')
    parser.add_argument('--test-pattern', action='store_true', help='Use generated test image (no webcam needed)')
    parser.add_argument('--no-mqtt', action='store_true', help='Disable MQTT status publishing')
    args = parser.parse_args()

    SERVER_URL = args.server

    # Set up MQTT — publish status, and obey commands on home/cam/{id}/cmd like the real firmware
    import threading
    snap_requested = threading.Event()
    cmd_topic = f"home/cam/{args.cam_id}/cmd"

    def on_connect(client, userdata, flags, reason_code, properties=None):
        client.subscribe(cmd_topic)
        print(f"[fake_cam] Listening for commands on {cmd_topic}")

    def on_message(client, userdata, msg):
        try:
            cmd = json.loads(msg.payload.decode())
        except ValueError:
            print(f"[fake_cam] Ignoring non-JSON command: {msg.payload!r}")
            return
        print(f"[fake_cam] Command: {cmd}")
        if cmd.get("snap"):
            snap_requested.set()
        # goto / patrol / recalibrate / threshold: nothing to do on a fake camera

    mqtt_client = None
    if HAS_MQTT and not args.no_mqtt:
        try:
            mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
            mqtt_client.on_connect = on_connect
            mqtt_client.on_message = on_message
            mqtt_client.connect(MQTT_BROKER, MQTT_PORT, keepalive=60)
            mqtt_client.loop_start()
            print(f"[fake_cam] MQTT connected to {MQTT_BROKER}:{MQTT_PORT}")
        except Exception as e:
            print(f"[fake_cam] MQTT not available ({e}), continuing without it.")
            mqtt_client = None

    # Set up image source
    if args.folder:
        source = load_images_from_folder(args.folder)
        source_name = f"folder:{args.folder}"
    elif args.test_pattern:
        source = None
        source_name = "test-pattern"
    else:
        source = None
        source_name = "webcam"

    print(f"[fake_cam] cam_id={args.cam_id}, source={source_name}, interval={args.interval}s")
    print(f"[fake_cam] Posting to {SERVER_URL}/api/frame")

    seq = 0
    captured = 0
    sent = 0
    t_start = time.time()

    # Status heartbeat every 10 s on its own thread, like the firmware (independent of frame rate)
    def heartbeat():
        while True:
            publish_status(mqtt_client, args.cam_id, captured, sent, time.time() - t_start)
            time.sleep(10)
    if mqtt_client:
        threading.Thread(target=heartbeat, daemon=True).start()

    try:
        while True:
            captured += 1

            # Get image bytes
            if args.folder and source:
                jpeg = next(source)
            elif args.test_pattern:
                jpeg = generate_test_jpeg()
            else:
                jpeg = capture_webcam_frame()

            seq += 1
            kind = "snap" if snap_requested.is_set() else args.kind
            snap_requested.clear()
            ok = post_frame(jpeg, args.cam_id, kind, seq, captured, sent + 1)
            if ok:
                sent += 1

            if args.single:
                break

            # Sleep until the next frame is due, but wake immediately on a snap command
            snap_requested.wait(args.interval)

    except KeyboardInterrupt:
        print(f"\n[fake_cam] Stopped. Sent {sent}/{captured} frames.")
    finally:
        if mqtt_client:
            mqtt_client.loop_stop()


if __name__ == '__main__':
    main()
