# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Publishes laptop battery status to MQTT every 30 seconds."""

import time
import logging
import threading
import psutil

log = logging.getLogger(__name__)

PUBLISH_INTERVAL = 30  # seconds


def start_battery_publisher(mqtt_publish_fn):
    """Starts a background thread that publishes the battery status over MQTT."""

    def _loop():
        while True:
            try:
                batt = psutil.sensors_battery()
                if batt:
                    payload = {
                        "pct": batt.percent,
                        "charging": batt.power_plugged or False,
                        "ts": time.time(),
                    }
                    mqtt_publish_fn("home/laptop/battery", payload)
                    log.debug(f"[battery] {payload['pct']}%, charging={payload['charging']}")
            except Exception as e:
                log.error(f"[battery] Error: {e}")
            time.sleep(PUBLISH_INTERVAL)

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    log.info("[battery] Publisher started.")
