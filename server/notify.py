# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Sends push alerts to Telegram. bot.py answers commands, and this file pushes alerts like a forgotten
item or an intrusion. It can be called from any thread, like the YOLO worker, the rules engine or the command line.

We don't go through the bot's Application because python-telegram-bot runs its own asyncio loop in another
thread, and calling into it from other threads is messy. The Bot API is plain HTTPS, so a small sender thread
using requests is easier. A slow upload on a bad network also never blocks YOLO or the rules.

Usage:
    from server import notify
    notify.send_alert("You left your keys on the door tray", photo=jpeg_bytes_or_path,
                      event_id=42, t_origin=departure_ts)

Quick test without the server: python -m server.notify "hello from the server"
"""

import os
import io
import time
import queue
import threading
import logging

import requests
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger(__name__)

BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
ALLOWED_IDS = {int(x) for x in os.getenv('TELEGRAM_ALLOWED_IDS', '').replace(' ', '').split(',')
               if x.lstrip('-').isdigit()}
API = f"https://api.telegram.org/bot{BOT_TOKEN}"
SEND_TIMEOUT_S = 20   # timeout for each Telegram request (s)

_q = queue.Queue()
_worker = None


def enabled():
    return bool(BOT_TOKEN) and bool(ALLOWED_IDS)


def send_alert(text, photo=None, event_id=None, t_origin=None):
    """Queues an alert for every allowlisted chat and returns right away.

    photo is JPEG bytes or a file path (optional).
    event_id is an events.id or a list of ids to mark notified=1 once it's sent (optional).
    t_origin is when the thing behind the alert happened, like the departure time. Used for the latency metric.
    """
    start()
    _q.put({"text": text, "photo": photo, "event_id": event_id,
            "t_origin": t_origin or time.time()})


def start():
    global _worker
    if _worker is None:
        _worker = threading.Thread(target=_run, name="notify", daemon=True)
        _worker.start()
        if not enabled():
            log.warning("[notify] TELEGRAM_BOT_TOKEN / TELEGRAM_ALLOWED_IDS not set, so alerts will only be logged")


def _run():
    while True:
        alert = _q.get()
        try:
            _deliver(alert)
        except Exception as e:
            log.exception(f"[notify] Failed to deliver alert: {e}")


def _deliver(alert):
    text, photo = alert["text"], alert["photo"]
    if not enabled():
        log.info(f"[notify] (dry run) ALERT: {text}")
        return

    if isinstance(photo, str):
        with open(photo, 'rb') as f:
            photo = f.read()

    delivered = 0
    for chat_id in ALLOWED_IDS:
        try:
            if photo:
                r = requests.post(f"{API}/sendPhoto", timeout=SEND_TIMEOUT_S,
                                  data={"chat_id": chat_id, "caption": text[:1024]},
                                  files={"photo": ("alert.jpg", io.BytesIO(photo), "image/jpeg")})
            else:
                r = requests.post(f"{API}/sendMessage", timeout=SEND_TIMEOUT_S,
                                  data={"chat_id": chat_id, "text": text})
            if r.ok:
                delivered += 1
            else:
                log.error(f"[notify] Telegram error for chat {chat_id}: {r.status_code} {r.text[:200]}")
        except requests.RequestException as e:
            log.error(f"[notify] Network error sending to chat {chat_id}: {e}")

    latency_ms = (time.time() - alert["t_origin"]) * 1000
    log.info(f"[notify] Alert delivered to {delivered}/{len(ALLOWED_IDS)} chats "
             f"in {latency_ms:.0f}ms: {text[:80]!r}")
    if delivered:
        from server.db import get_db, record_metric
        db = get_db()
        record_metric("alert_latency_ms", latency_ms, db=db)
        ids = alert["event_id"]
        ids = [ids] if isinstance(ids, int) else list(ids or [])
        if ids:   # one alert can cover several events, like "keys and wallet" on one zone
            db.execute(f"UPDATE events SET notified=1 WHERE id IN ({','.join('?' * len(ids))})", ids)
        db.commit()
        db.close()


if __name__ == '__main__':
    import sys
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if not enabled():
        sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_IDS in .env first.")
    _deliver({"text": " ".join(sys.argv[1:]) or "Test alert from the home monitor",
              "photo": None, "event_id": None, "t_origin": time.time()})
