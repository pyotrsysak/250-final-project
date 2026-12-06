# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Telegram bot — answers commands (pull). Push alerts live in notify.py.

Long polling: the bot makes outbound HTTPS requests to Telegram, so it works from any network
(phone hotspot, home Wi-Fi, USC) with no port forwarding or public IP.

Only allowlisted user IDs (TELEGRAM_ALLOWED_IDS in .env) get answers. Anyone else is ignored,
but their ID is logged, which is also the easiest way to find your own ID: message the bot
once and read the server log.
"""

import asyncio
import json
import time
import logging

from server.notify import BOT_TOKEN, ALLOWED_IDS

log = logging.getLogger(__name__)

SNAP_TIMEOUT_S = 8          # how long /snap waits for the camera to send + YOLO to process
CAM_NAMES = {1: "cam1", 2: "cam2", 3: "cam3"}

HELP = """Did I Forget It? 🏠

/status — cameras, away mode, battery
/snap [camera] — fresh photo (e.g. /snap 2, /snap desk, or /snap for all)
/where <item> — where did I last see it?
/history <item> — recent events for an item
/sethome — set home (then send your location)
/away, /home — toggle away mode by hand
/battery — laptop battery
/recalibrate — re-learn the empty background (clear the surfaces first!)
/testalert — send a test push alert

📍 Automatic departure: share your Live Location with me once
(📎 → Location → Share My Live Location → until I turn it off).
When you go 150 m from home I check what you left behind; when you're back, away mode turns off."""


# ------------------------------------------------------------------ helpers
def _allowed(update):
    user = update.effective_user
    if user and user.id in ALLOWED_IDS:
        return True
    who = f"{user.id} (@{user.username})" if user else "unknown"
    log.warning(f"[bot] Ignored message from unauthorized user {who}. "
                f"Add the number to TELEGRAM_ALLOWED_IDS in .env to allow them.")
    return False


def guarded(fn):
    """Decorator: allowlist check + never let one handler's exception kill the bot."""
    async def wrapper(update, context):
        if not _allowed(update):
            return
        try:
            await fn(update, context)
        except Exception as e:
            log.exception(f"[bot] /{fn.__name__} failed: {e}")
            await update.effective_message.reply_text(f"⚠️ Something broke: {e}")
    wrapper.__name__ = fn.__name__
    return wrapper


def _ago(ts):
    if not ts:
        return "never"
    s = int(time.time() - ts)
    return f"{s}s ago" if s < 60 else f"{s // 60}m ago" if s < 3600 else f"{s // 3600}h ago"


def _db():
    from server.db import get_db
    return get_db()


def _resolve_target(arg):
    """'2' / 'cam2' / 'desk' → list of (cam_id, preset or None, zone row or None)."""
    db = _db()
    try:
        if not arg:
            return [(cid, None, None) for cid in CAM_NAMES]
        a = arg.lower().replace("cam", "").strip()
        if a.isdigit() and int(a) in CAM_NAMES:
            return [(int(a), None, None)]
        z = db.execute("SELECT * FROM zones WHERE lower(name)=?", (arg.lower(),)).fetchone() \
            or db.execute("SELECT * FROM zones WHERE lower(name) LIKE ?", (f"%{arg.lower()}%",)).fetchone()
        if z:
            z = dict(z)
            return [(z["cam_id"], z["preset"] if z["cam_id"] == 1 else None, z)]
        return []
    finally:
        db.close()


def _zones_for(cam_id, preset):
    db = _db()
    rows = db.execute("SELECT * FROM zones WHERE cam_id=? AND preset=?",
                      (cam_id, preset or 0)).fetchall()
    db.close()
    return [dict(r) for r in rows]


def _latest_frame_row(cam_id, preset=None):
    db = _db()
    if preset is None:
        row = db.execute("SELECT * FROM frames WHERE cam_id=? ORDER BY ts DESC LIMIT 1", (cam_id,)).fetchone()
    else:
        row = db.execute("SELECT * FROM frames WHERE cam_id=? AND preset=? ORDER BY ts DESC LIMIT 1",
                         (cam_id, preset)).fetchone()
    db.close()
    return dict(row) if row else None


# ------------------------------------------------------------------ commands
@guarded
async def cmd_help(update, context):
    await update.message.reply_text(HELP)


@guarded
async def cmd_status(update, context):
    from server import rules, pipeline
    import psutil
    db = _db()
    cams = db.execute("SELECT * FROM cameras ORDER BY id").fetchall()
    db.close()
    st = rules.status()
    lines = [f"Away mode: {'ON 🔒' if st['away'] else 'OFF 🏠'}"]
    if not st["away"] and st["departure_in_s"] is not None:
        lines.append(f"👀 Nobody on camera — departure in {st['departure_in_s']:.0f}s")
    loc = st.get("location") or {}
    if not loc.get("home_set"):
        lines.append("📍 Home not set: /sethome")
    elif not loc.get("people"):
        lines.append("📍 Nobody is sharing their live location with me yet")
    for p in loc.get("people", []):
        lines.append(f"📍 {p['name']}: {'home' if p['inside'] else 'away'}, {_dist(p['dist_m'])} from home "
                     f"({'live' if p['live'] else 'last'} fix {_ago(time.time() - p['age_s'])})")
    for c in cams:
        online = c["last_seen"] and time.time() - c["last_seen"] < 30
        saved = f", {100 - 100 * c['sent'] // c['captured']}% frames filtered" if c["captured"] else ""
        lines.append(f"{'🟢' if online else '🔴'} {c['name']}: seen {_ago(c['last_seen'])}, "
                     f"RSSI {c['rssi'] if c['rssi'] is not None else '?'}{saved}")
    batt = psutil.sensors_battery()
    if batt:
        lines.append(f"🔋 Laptop {batt.percent:.0f}% {'(charging)' if batt.power_plugged else '(on battery)'}")
    lines.append(f"YOLO queue: {pipeline.queue_depth()}")
    await update.message.reply_text("\n".join(lines))


@guarded
async def cmd_snap(update, context):
    """MQTT snap (+ patrol goto) → wait for the frame to arrive and be processed → reply photo."""
    from server import pipeline, mqtt_bridge
    from server.annotate import annotate

    arg = " ".join(context.args).strip()
    targets = _resolve_target(arg)
    if not targets:
        await update.message.reply_text(f"Don't know '{arg}'. Try a camera (1-3) or its name (e.g. desk).")
        return

    t0 = time.time()
    for cam_id, preset, zone in targets:
        if preset is not None:
            mqtt_bridge.send_cam_command(cam_id, {"goto": preset})
        mqtt_bridge.send_cam_command(cam_id, {"snap": True})
    await update.message.reply_chat_action("upload_photo")

    async def one(cam_id, preset, zone):
        f = await asyncio.to_thread(pipeline.wait_for_frame, cam_id, t0, preset, SNAP_TIMEOUT_S)
        if f:
            dets, path, ts, note = f["yolo"].get("detections", []), f["path"], f["ts"], ""
        else:
            row = _latest_frame_row(cam_id, preset)
            if not row:
                if len(targets) == 1:
                    await update.message.reply_text(f"{CAM_NAMES[cam_id]} didn't answer and has no frames yet.")
                return
            dets = json.loads(row["yolo_json"] or "{}").get("detections", [])
            path, ts = row["path"], row["ts"]
            note = f"\n⚠️ camera didn't answer in {SNAP_TIMEOUT_S}s — this is the latest frame"
        sees = ", ".join(sorted({d["class"] for d in dets})) or "nothing YOLO recognizes"
        photo = annotate(path, dets, _zones_for(cam_id, preset), crop_zone=zone,
                         highlight_zone_id=zone["id"] if zone else None)
        title = f"{CAM_NAMES[cam_id]}" + (f" · {zone['name']}" if zone else "")
        await update.message.reply_photo(
            photo, caption=f"📸 {title} — {time.strftime('%H:%M:%S', time.localtime(ts))} "
                           f"({_ago(ts)})\nSees: {sees}{note}")
        if f:
            from server.db import record_metric
            record_metric("snap_latency_ms", (time.time() - t0) * 1000)

    await asyncio.gather(*(one(*t) for t in targets))


@guarded
async def cmd_where(update, context):
    if not context.args:
        await update.message.reply_text("Usage: /where <item>   e.g. /where keys")
        return
    item = " ".join(context.args).lower()
    db = _db()
    # Latest state of each zone; report the ones that currently contain the item
    rows = db.execute("""
        SELECT z.*, s.items, s.ts AS state_ts, s.frame_id
        FROM zones z JOIN zone_states s ON s.id = (
            SELECT id FROM zone_states WHERE zone_id = z.id ORDER BY ts DESC LIMIT 1)
    """).fetchall()
    hits = [dict(r) for r in rows if any(item in i.lower() for i in json.loads(r["items"]))]
    last_ev = db.execute("SELECT e.*, z.name AS zone_name FROM events e LEFT JOIN zones z ON z.id=e.zone_id "
                         "WHERE lower(e.item) LIKE ? ORDER BY e.ts DESC LIMIT 1", (f"%{item}%",)).fetchone()
    db.close()

    if not hits:
        msg = f"I don't see {item} on any camera right now."
        if last_ev:
            msg += f"\nLast event: {last_ev['type']} on {last_ev['zone_name'] or '?'} {_ago(last_ev['ts'])}."
        await update.message.reply_text(msg)
        return
    from server.annotate import annotate
    for z in hits:
        db = _db()
        frame = db.execute("SELECT path FROM frames WHERE id=?", (z["frame_id"],)).fetchone()
        db.close()
        caption = f"🔎 {item} → {z['name']} (as of {_ago(z['state_ts'])})"
        if frame:
            await update.message.reply_photo(annotate(frame["path"], zones=[z], crop_zone=z), caption=caption)
        else:
            await update.message.reply_text(caption)


@guarded
async def cmd_history(update, context):
    item = " ".join(context.args).lower()
    db = _db()
    if item:
        rows = db.execute("SELECT e.*, z.name AS zone_name FROM events e LEFT JOIN zones z ON z.id=e.zone_id "
                          "WHERE lower(e.item) LIKE ? ORDER BY e.ts DESC LIMIT 10", (f"%{item}%",)).fetchall()
    else:
        rows = db.execute("SELECT e.*, z.name AS zone_name FROM events e LEFT JOIN zones z ON z.id=e.zone_id "
                          "ORDER BY e.ts DESC LIMIT 10").fetchall()
    db.close()
    if not rows:
        await update.message.reply_text(f"No events{' for ' + item if item else ''} yet.")
        return
    lines = [f"{time.strftime('%a %H:%M', time.localtime(r['ts']))}  {r['type']}"
             f"{' · ' + r['item'] if r['item'] else ''}{' @ ' + r['zone_name'] if r['zone_name'] else ''}"
             for r in rows]
    await update.message.reply_text("\n".join(lines))


@guarded
async def cmd_away(update, context):
    from server import rules
    rules.set_away(True)
    await update.message.reply_text(
        f"Away mode ON 🔒 Checking your cameras for anything you left…\n"
        f"Intrusion alerts arm in {rules.MANUAL_AWAY_GRACE_S:.0f}s (time to walk out).")


@guarded
async def cmd_home(update, context):
    from server import rules
    rules.set_away(False)
    await update.message.reply_text("Welcome home! Away mode OFF 🏠")


def _dist(m):
    return f"{m:.0f} m" if m < 1000 else f"{m / 1000:.1f} km"


@guarded
async def cmd_sethome(update, context):
    context.user_data["await_home"] = True
    await update.message.reply_text(
        "Send me your current location while you're at home:\n📎 → Location → Send My Current Location")


@guarded
async def on_location(update, context):
    """Location messages AND live-location updates (Telegram sends those as edits of the message)."""
    from server import location
    msg = update.effective_message
    loc = msg.location
    user = update.effective_user
    name = user.first_name or str(user.id)
    say = lambda text: context.bot.send_message(chat_id=msg.chat_id, text=text)

    if context.user_data.pop("await_home", False):
        location.set_home(loc.latitude, loc.longitude)
        acc = f" (±{loc.horizontal_accuracy:.0f} m)" if loc.horizontal_accuracy else ""
        await say(f"🏠 Home set{acc}. Now share your Live Location with me "
                  f"(📎 → Location → Share My Live Location → until I turn it off) "
                  f"and I'll notice when you leave.")
        return

    # Live location: still live until the original message date + live_period
    live_until = msg.date.timestamp() + loc.live_period if loc.live_period else None
    event, dist = location.on_location(user.id, name, loc.latitude, loc.longitude,
                                       accuracy=loc.horizontal_accuracy, live_until=live_until)
    if event == "no_home":
        await say("I don't know where home is yet: send /sethome first.")
    elif event == "left":
        await say(f"👋 You left home ({_dist(dist)} away). Away mode ON: checking what you left behind…")
    elif event == "arrived":
        await say("🏠 Welcome home! Away mode OFF.")
    elif event == "first":
        where = "at home" if dist <= location.HOME_RADIUS_M else f"{_dist(dist)} from home"
        await say(f"📍 Got your {'live ' if live_until else ''}location: you're {where}. "
                  + ("I'll notice when you leave." if live_until else
                     "Share your Live Location so I can tell when you leave."))
    # every other live update: silent


@guarded
async def cmd_battery(update, context):
    import psutil
    batt = psutil.sensors_battery()
    if batt:
        await update.message.reply_text(
            f"🔋 {batt.percent:.0f}%, {'charging' if batt.power_plugged else 'on battery'}")
    else:
        await update.message.reply_text("Battery info not available.")


@guarded
async def cmd_recalibrate(update, context):
    from server import mqtt_bridge, zones
    n = zones.recalibrate()
    for cam_id in CAM_NAMES:
        mqtt_bridge.send_cam_command(cam_id, {"recalibrate": True})
    await update.message.reply_text(f"♻️ Recalibrating {n} camera(s). "
                                    f"Each camera's next still frame becomes its empty background: anything that shows up later gets flagged.")


@guarded
async def cmd_testalert(update, context):
    """Exercise the real push path (notify.py), not just a reply."""
    from server import notify
    row = None
    for cam_id in CAM_NAMES:
        r = _latest_frame_row(cam_id)
        if r and (row is None or r["ts"] > row["ts"]):
            row = r
    notify.send_alert("🔔 Test alert — push path works. (This is what a forgotten-item alert looks like.)",
                      photo=row["path"] if row else None)
    await update.message.reply_text("Queued a test alert to everyone on the allowlist.")


@guarded
async def on_text(update, context):
    # Free-text questions ("is my charger on the desk?") come in M8.
    await update.message.reply_text("Free-text questions are coming soon. For now:\n\n" + HELP)


# ------------------------------------------------------------------ startup
def start_bot():
    """Start the bot with long polling in a background thread."""
    if not BOT_TOKEN:
        log.warning("[bot] No TELEGRAM_BOT_TOKEN set, bot disabled.")
        return None
    if not ALLOWED_IDS:
        log.warning("[bot] TELEGRAM_ALLOWED_IDS is empty — the bot will ignore everyone. "
                    "Message it once and copy your ID from the 'unauthorized user' log line.")

    from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, filters
    import threading

    app = ApplicationBuilder().token(BOT_TOKEN).build()
    for name, fn in [("start", cmd_help), ("help", cmd_help), ("status", cmd_status),
                     ("snap", cmd_snap), ("where", cmd_where), ("history", cmd_history),
                     ("away", cmd_away), ("home", cmd_home), ("sethome", cmd_sethome), ("battery", cmd_battery),
                     ("recalibrate", cmd_recalibrate), ("testalert", cmd_testalert)]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(filters.LOCATION, on_location))   # also matches live-location edits

    def _run():
        # Non-main thread: needs its own event loop, and can't install signal handlers.
        asyncio.set_event_loop(asyncio.new_event_loop())
        log.info("[bot] Starting Telegram bot (long polling)...")
        app.run_polling(drop_pending_updates=True, stop_signals=None)

    threading.Thread(target=_run, name="telegram-bot", daemon=True).start()
    return app
