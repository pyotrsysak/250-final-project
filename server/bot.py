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
/where <item> — where is it / where was it last seen?
/history <item> — recent events for an item
/sethome — set home (then send your location)
/away, /home — toggle away mode by hand
/battery — laptop battery
/recalibrate — re-learn the empty background (clear the surfaces first!)
/testalert — send a test push alert

💬 Or just ask: "where are my keys?", "is my calculator on the desk?",
"did I take my wallet?", "what's on the desk?"

📍 Automatic departure: share your Live Location with me once
(📎 → Location → Share My Live Location → until I turn it off).
When you leave home I check what you left behind and remind you; I don't message you about where you are."""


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


def _now_photo(c):
    """Photo for a camera view in an answer: what it sees right now (latest frame with nobody in it,
    from the last 30 s), else the frame its item list came from (older, but it shows the items)."""
    if c.get("online"):
        db = _db()
        row = db.execute("SELECT path FROM frames WHERE cam_id=? AND preset IS ? AND person_present=0 AND ts > ? "
                         "ORDER BY id DESC LIMIT 1", (c["cam_id"], c["preset"], time.time() - 30)).fetchone()
        db.close()
        if row:
            return row["path"]
    return c["frame_path"]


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
    """/where keys: same answer as asking "where are my keys?" (log first, fresh look before "no")."""
    if not context.args:
        await update.message.reply_text("Usage: /where <item>   e.g. /where keys\n(or just ask: where are my keys?)")
        return
    from server import items
    db = _db()
    item = items.resolve(" ".join(context.args), db)
    db.close()
    await _answer_item(update, "where", item, None)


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
    # Everything else is silent on purpose: this app is about your stuff, not your whereabouts. Leaving only
    # shows up as the forgotten-item reminder (if anything was left); /status shows the distance if needed.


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


# ------------------------------------------------------------------ questions ("where are my keys?")
# Claude only routes the question (intent / item / camera); every answer below comes from SQLite
# (server/items.py) or, before saying "no", from a fresh photo + llm.look_for.
EXAMPLES = """Ask me things like:
• where are my keys?
• is my calculator on the desk?
• did I leave my wallet at home?
• did I take my wallet? / when did I take my meds?
• what's on the desk?"""


def _when(ts):
    """'3:29 PM' today, 'yesterday 3:29 PM', 'Sat 3:29 PM' (within a week), else 'Dec 1 3:29 PM'."""
    if not ts:
        return "?"
    d, now = time.localtime(ts), time.localtime()
    t = time.strftime("%-I:%M %p", d)
    day = lambda x: time.strftime("%Y-%m-%d", x)
    if day(d) == day(now):
        return t
    if day(d) == day(time.localtime(time.time() - 86400)):
        return f"yesterday {t}"
    return time.strftime("%a " if time.time() - ts < 6 * 86400 else "%b %-d ", d) + t


def _plural(item):
    return item.endswith("s") and not item.endswith("ss")      # keys, glasses, cards, earbuds


def _is(item):
    return "are" if _plural(item) else "is"


def _is_not(item):
    return "aren't" if _plural(item) else "isn't"


def _was(item):
    return "were" if _plural(item) else "was"


def _a(item):
    """'a pen' / 'an id card' / 'keys' (never 'a keys')."""
    return "" if _plural(item) else ("an " if item[:1] in "aeiou" else "a ")


def _img(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except (OSError, TypeError):
        return None


async def _send(update, text, photo_path=None):
    photo = _img(photo_path) if photo_path else None
    if photo:
        await update.message.reply_photo(photo, caption=text[:1024])
    else:
        await update.message.reply_text(text)


def _match_camera(name, cams):
    """Claude's camera field ('desk', 'desk (camera 3)', 'camera 3') → a cameras() entry or None."""
    import re
    n = re.sub(r"\s*\(.*\)", "", (name or "").lower()).strip()
    if not n:
        return None
    for c in cams:
        if c["name"].lower() == n:
            return c
    digits = n.replace("camera", "").replace("cam", "").strip()
    if digits.isdigit():
        return next((c for c in cams if c["cam_id"] == int(digits)), None)
    return next((c for c in cams if n in c["name"].lower() or c["name"].lower() in n), None)


async def _fresh_looks(item, targets):
    """Snap each online target camera, then ask Claude whether the item is in the new photo.
    Returns [(camera, photo_path or None, {"present", "where"} or None)]."""
    from server import mqtt_bridge, pipeline, llm
    t0 = time.time()
    for c in targets:
        mqtt_bridge.send_cam_command(c["cam_id"], {"snap": True})

    async def one(c):
        f = await asyncio.to_thread(pipeline.wait_for_frame, c["cam_id"], t0, None, SNAP_TIMEOUT_S)
        path = f["path"] if f else None
        if not path:                                   # no answer: use its latest frame if it's recent
            row = _latest_frame_row(c["cam_id"])
            path = row["path"] if row and time.time() - row["ts"] < 30 else None
        if not path:
            return c, None, None
        return c, path, await asyncio.to_thread(llm.look_for, path, item, c["name"])

    return await asyncio.gather(*(one(c) for c in targets))


async def _answer_item(update, intent, item, cam):
    """One item question → reply (text + photo). intent: where / is_on / taken / brought."""
    from server import items
    db = _db()
    st = items.status(item, db)
    cams = items.cameras(db)
    removed = items.recent(db, item, "item_removed", 3)
    added = items.recent(db, item, "item_added", 3)
    db.close()
    P = items.place
    here = [h for h in st["here"] if cam is None or h["zone_id"] == cam["zone_id"]]
    here_live = [h for h in here if h["online"]]

    if intent == "taken":
        if here_live:
            h = here_live[0]
            await _send(update, f"No, your {item} {_is(item)} still on {P(h['name'])} (there since {_when(h['since'])}).", _now_photo(h))
        elif removed:
            r = removed[0]
            before = "; ".join(f"{_when(x['ts'])} from {P(x['where_name'] or '?')}" for x in removed[1:])
            ls = st["last_seen"]
            await _send(update, f"Yes, your {item} {_was(item)} taken from {P(r['where_name'] or '?')} at {_when(r['ts'])}."
                        + (f"\nBefore that: {before}." if before else ""), ls["path"] if ls else None)
        else:
            await _send(update, f"I haven't seen your {item} being taken from any camera."
                        if st["ever_seen"] else f"I've never seen {_a(item)}{item} on any camera.")
        return

    if intent == "brought":
        if added:
            a = added[0]
            more = "; ".join(f"{_when(x['ts'])} on {P(x['where_name'] or '?')}" for x in added[1:])
            still = (f" {'They are' if _plural(item) else 'It is'} still there." if any(h["name"] == a["where_name"] for h in here_live) else "")
            await _send(update, f"Your {item} {_was(item)} put on {P(a['where_name'] or '?')} at {_when(a['ts'])}.{still}"
                        + (f"\nBefore that: {more}." if more else ""),
                        _now_photo(here_live[0]) if here_live else None)
        else:
            await _send(update, f"I've never seen {_a(item)}{item} put down on any camera.")
        return

    # where / is_on: answer from the log when it lists the item…
    if here_live:
        for h in here_live:
            text = (f"✅ Yes, your {item} {_is(item)} on {P(h['name'])}" if intent == "is_on" else f"📍 Your {item} {_is(item)} on {P(h['name'])}")
            await _send(update, f"{text} (there since {_when(h['since'])}).", _now_photo(h))
        return

    # …otherwise take a fresh look before saying "no" (it may have been named differently, or missed)
    targets = [c for c in ([cam] if cam else cams) if c["online"]]
    looks = []
    if targets:   # no "taking a look…" message: "fresh look" is only said when it finds the item
        await update.message.reply_chat_action("upload_photo")
        looks = await _fresh_looks(item, targets)
    found = [(c, path, r) for c, path, r in looks if r and r["present"]]
    if found:
        for c, path, r in found:
            where = f" ({r['where']})" if r["where"] else ""
            await _send(update, f"✅ Yes, I just took a fresh look: your {item} {_is(item)} on {P(c['name'])}{where}.", path)
        return

    lines, photo = [], None
    looked = [c for c, path, r in looks if r is not None]
    if cam and not cam["online"]:
        lines.append(f"⚠️ The camera on {P(cam['name'])} is offline (last heard {_when(cam['last_seen'])}), so I can't look now.")
    elif cam:
        lines.append(f"❌ No, your {item} {_is_not(item)} on {P(cam['name'])}.")
        photo = next((path for c, path, r in looks if path), None)
    elif looked:
        lines.append(f"❌ Your {item} {_is_not(item)} on any camera.")
        # Photo: a fresh one of where it was last seen (the spot now, without it). Not the old photo with
        # the item still in it, which looked like a contradiction next to "isn't on any camera".
        last_where = removed[0]["where_name"] if removed else (st["last_seen"] or {}).get("where_name")
        photo = next((path for c, path, r in looks if path and c["name"] == last_where), None) \
            or next((path for c, path, r in looks if path), None)
    else:
        lines.append(f"❌ Your {item} isn't on any camera I can see right now (no camera answered).")
    for h in here:                                     # listed on the asked camera, but it's offline
        lines.append(f"📍 {'They were' if _plural(item) else 'It was'} on {P(h['name'])} when that camera went offline ({_when(h['last_seen'])}).")
        photo = photo or h["frame_path"]
    elsewhere = [h for h in st["here"] if h not in here]
    for h in elsewhere:                                # asked about the desk, but it's on another camera
        lines.append(f"📍 But {'they are' if _plural(item) else 'it is'} on {P(h['name'])} (since {_when(h['since'])}"
                     + ("" if h["online"] else ", camera offline now") + ").")
        photo = photo or _now_photo(h)
    if not here and not elsewhere:
        ls = st["last_seen"]
        if removed:
            lines.append(f"Last seen on {P(removed[0]['where_name'] or '?')}: taken at {_when(removed[0]['ts'])}.")
        elif ls:
            lines.append(f"Last seen on {P(ls['where_name'])} at {_when(ls['ts'])}.")
        elif not st["ever_seen"]:
            lines.append(f"I've never seen {_a(item)}{item} on any camera.")
        if ls:
            photo = photo or ls["path"]
    await _send(update, "\n".join(lines), photo)


async def _answer_what_on(update, cam, cams):
    from server import items
    core = set(items.get_core())
    P = items.place
    for c in ([cam] if cam else cams):
        if not c["online"] and not cam:
            continue                                   # "what did I leave behind?" → live cameras only
        names = [("🔔 " if i in core else "") + i for i in c["items"]]
        text = (f"On {P(c['name'])} now: {', '.join(names)}." if names else f"Nothing on {P(c['name'])} right now.")
        if not c["online"]:
            text += f"\n⚠️ Camera offline: this is from {_when(c['state_ts'])}."
        await _send(update, text, _now_photo(c))
    if not cam and not any(c["online"] for c in cams):
        await update.message.reply_text("No camera is online right now.")


@guarded
async def on_text(update, context):
    """Free-text question → Claude routes it (intent, items, camera) → answered from the log."""
    from server import items, llm
    text = (update.message.text or "").strip()
    db = _db()
    cams = items.cameras(db)
    known = items.known_items(db)[:80]
    db.close()
    await update.message.reply_chat_action("typing")
    q = await asyncio.to_thread(llm.parse_question, text, [f"{c['name']} (camera {c['cam_id']})" for c in cams], known)
    if not q:
        await update.message.reply_text("Sorry, I couldn't read that one (Claude didn't answer). " + EXAMPLES)
        return
    cam = _match_camera(q["camera"], cams)
    log.info(f"[bot] question {text!r} → {q} (camera: {cam['name'] if cam else 'any'})")
    if q["intent"] == "what_on":
        await _answer_what_on(update, cam, cams)
    elif q["intent"] == "other" or not q["items"]:
        await update.message.reply_text("I only know about things on the cameras. " + EXAMPLES)
    else:
        db = _db()
        names = list(dict.fromkeys(items.resolve(i, db) for i in q["items"]))[:3]
        db.close()
        for item in names:
            await _answer_item(update, q["intent"], item, cam)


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
