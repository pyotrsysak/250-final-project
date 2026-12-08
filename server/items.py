# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
"""What the system knows about each item, like where it is now and when it showed up or left.

The Telegram bot uses this for questions like "where are my keys?" and /where, and the rules use it for
forgotten items. All the answers come from SQLite. zone_states has what each camera sees right now and
events has the item_added and item_removed history. Claude only turns a free-text question into an
intent, item and camera (llm.parse_question). It never supplies the answer, so it can't make up where
something is.

Core items (wallet, keys and id card by default) get reminded about by every camera when you leave, on
top of each camera's own take-with list.
"""

import json
import time

from server.db import get_db
from server.llm import normalize_item

DEFAULT_CORE = ["wallet", "keys", "id card"]
ANY_ITEM = "anything"          # take-with wildcard that means remind about any object on the camera
ONLINE_WINDOW_S = 30           # online if heard from within this many seconds (same as app.py and rules.py)


# ------------------------------------------------------------------ core items / reminder lists
def get_core(db=None):
    own = db is None
    db = db or get_db()
    row = db.execute("SELECT value FROM settings WHERE key='core_items'").fetchone()
    if own:
        db.close()
    return json.loads(row["value"]) if row else list(DEFAULT_CORE)


def set_core(items):
    items = sorted({normalize_item(i) for i in items if str(i).strip()} - {ANY_ITEM})
    db = get_db()
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('core_items', ?)", (json.dumps(items),))
    db.commit()
    db.close()
    return items


def reminders_for(take_with, core):
    """Turns a camera's take-with list into (anything?, set of item names). take_with can be JSON text or a list."""
    tw = json.loads(take_with or "[]") if isinstance(take_with, str) else list(take_with or [])
    return ANY_ITEM in tw, set(core) | {i for i in tw if i != ANY_ITEM}


# ------------------------------------------------------------------ helpers
def place(name):
    """Adds "the" so a name reads naturally, like "on the desk". Names like cam3 stay as they are."""
    return name if name.lower().startswith("cam") else f"the {name}"


def cameras(db):
    """One entry per camera view with its name, whether it's online and what it sees right now."""
    now = time.time()
    rows = db.execute("""
        SELECT z.id AS zone_id, z.cam_id, z.preset, z.name, z.take_with_items, c.last_seen,
               s.items, s.ts AS state_ts, s.frame_id, f.path AS frame_path
        FROM zones z LEFT JOIN cameras c ON c.id = z.cam_id
        LEFT JOIN zone_states s ON s.id = (SELECT id FROM zone_states WHERE zone_id = z.id ORDER BY ts DESC LIMIT 1)
        LEFT JOIN frames f ON f.id = s.frame_id
        ORDER BY z.cam_id, z.preset""").fetchall()
    out = []
    for r in rows:
        c = dict(r)
        c["items"] = json.loads(c["items"]) if c["items"] else []
        c["online"] = bool(c["last_seen"] and now - c["last_seen"] < ONLINE_WINDOW_S)
        out.append(c)
    return out


def known_items(db):
    """Every item name the cameras have ever reported, most recent first."""
    rows = db.execute("SELECT item FROM events WHERE item IS NOT NULL AND type IN ('item_added','item_removed') "
                      "GROUP BY item ORDER BY MAX(ts) DESC").fetchall()
    names = [r["item"] for r in rows]
    for c in cameras(db):
        names += [i for i in c["items"] if i not in names]
    return names


def resolve(word, db):
    """Maps the user's word to the name the system uses, like 'key' to 'keys' or 'id' to 'id card' if that's been seen."""
    n = normalize_item(word)
    known = known_items(db)
    if n in known:
        return n
    for k in known:                                   # whole-word match, most recent first
        if n in k.split() or k in n.split():
            return k
    return n


def _event(db, item, etype, zone_id=None):
    q = ("SELECT e.ts, e.zone_id, e.frame_id, z.name AS where_name, f.path FROM events e "
         "LEFT JOIN zones z ON z.id = e.zone_id LEFT JOIN frames f ON f.id = e.frame_id "
         "WHERE e.item = ? AND e.type = ?" + (" AND e.zone_id = ?" if zone_id else "") + " ORDER BY e.ts DESC LIMIT 1")
    r = db.execute(q, (item, etype, zone_id) if zone_id else (item, etype)).fetchone()
    return dict(r) if r else None


def _last_visible(db, item):
    """The last time any camera listed the item, with its zone, time and frame path."""
    r = db.execute("""SELECT s.zone_id, s.ts, z.name AS where_name, f.path FROM zone_states s
                      JOIN zones z ON z.id = s.zone_id LEFT JOIN frames f ON f.id = s.frame_id
                      WHERE s.items LIKE ? ORDER BY s.ts DESC LIMIT 1""", (f'%{json.dumps(item)}%',)).fetchone()
    return dict(r) if r else None


def status(item, db):
    """Everything we know about one item right now."""
    item = normalize_item(item)
    here = []
    for c in cameras(db):
        if item in c["items"]:
            added = _event(db, item, "item_added", c["zone_id"])
            here.append({**c, "since": added["ts"] if added else c["state_ts"]})
    removed = _event(db, item, "item_removed")
    added = _event(db, item, "item_added")
    last_seen = None if any(h["online"] for h in here) else _last_visible(db, item)
    return {"item": item, "here": here, "last_removed": removed, "last_added": added,
            "last_seen": last_seen, "ever_seen": bool(here or removed or added or last_seen)}


def recent(db, item, etype, n=3):
    rows = db.execute("SELECT e.ts, z.name AS where_name FROM events e LEFT JOIN zones z ON z.id = e.zone_id "
                      "WHERE e.item = ? AND e.type = ? ORDER BY e.ts DESC LIMIT ?", (item, etype, n)).fetchall()
    return [dict(r) for r in rows]
