# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

"""Telegram bot — long polling, allowlisted users only."""

import os
import logging
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger(__name__)

BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '')
ALLOWED_IDS = set()
_allowed_raw = os.getenv('TELEGRAM_ALLOWED_IDS', '')
if _allowed_raw:
    ALLOWED_IDS = {int(x.strip()) for x in _allowed_raw.split(',') if x.strip()}


def _check_allowed(update):
    """Return True if the user is in the allowlist."""
    user_id = update.effective_user.id
    if user_id not in ALLOWED_IDS:
        log.warning(f"[bot] Unauthorized user {user_id}")
        return False
    return True


async def cmd_status(update, context):
    if not _check_allowed(update):
        return
    from server.db import get_db
    db = get_db()
    cams = db.execute("SELECT id, name, last_seen, rssi FROM cameras").fetchall()
    db.close()

    from server.rules import is_away
    lines = [f"Away mode: {'ON' if is_away() else 'OFF'}"]
    for c in cams:
        last = f"{c['last_seen']:.0f}" if c['last_seen'] else "never"
        lines.append(f"  {c['name']}: last_seen={last}, rssi={c['rssi']}")
    await update.message.reply_text("\n".join(lines))


async def cmd_snap(update, context):
    if not _check_allowed(update):
        return
    # Stub — will trigger MQTT snap command and wait for frame
    await update.message.reply_text("Snap requested. (Not yet implemented)")


async def cmd_where(update, context):
    if not _check_allowed(update):
        return
    if not context.args:
        await update.message.reply_text("Usage: /where <item>")
        return
    item = " ".join(context.args).lower()
    await update.message.reply_text(f"Searching for '{item}'... (Not yet implemented)")


async def cmd_history(update, context):
    if not _check_allowed(update):
        return
    await update.message.reply_text("History query not yet implemented.")


async def cmd_away(update, context):
    if not _check_allowed(update):
        return
    from server.rules import set_away
    set_away(True)
    await update.message.reply_text("Away mode ON. I'll alert you if anything happens.")


async def cmd_home(update, context):
    if not _check_allowed(update):
        return
    from server.rules import set_away
    set_away(False)
    await update.message.reply_text("Welcome home! Away mode OFF.")


async def cmd_battery(update, context):
    if not _check_allowed(update):
        return
    import psutil
    batt = psutil.sensors_battery()
    if batt:
        await update.message.reply_text(
            f"Battery: {batt.percent}%, {'charging' if batt.power_plugged else 'on battery'}"
        )
    else:
        await update.message.reply_text("Battery info not available.")


def start_bot():
    """Start the Telegram bot in a background thread."""
    if not BOT_TOKEN:
        log.warning("[bot] No TELEGRAM_BOT_TOKEN set, bot disabled.")
        return None

    from telegram.ext import ApplicationBuilder, CommandHandler
    import threading

    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("snap", cmd_snap))
    app.add_handler(CommandHandler("where", cmd_where))
    app.add_handler(CommandHandler("history", cmd_history))
    app.add_handler(CommandHandler("away", cmd_away))
    app.add_handler(CommandHandler("home", cmd_home))
    app.add_handler(CommandHandler("battery", cmd_battery))

    def _run():
        log.info("[bot] Starting Telegram bot (long polling)...")
        app.run_polling(drop_pending_updates=True)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    log.info("[bot] Bot thread started.")
    return app
