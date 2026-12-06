# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
"""What the system knows about each item: where it is now, when it came and went.

Shared by the Telegram bot (questions like "where are my keys?", /where) and the dashboard's Items page.
The facts come from SQLite only:
  zone_states  what each camera lists right now (its latest row)
  events       item_added / item_removed history (when things were brought into view or taken)
Claude only turns a free-text question into (intent, item, camera) (llm.parse_question); it never
supplies the answer, so it can't invent where something is.

Core items (settings key 'core_items', default wallet / keys / id card): every camera reminds you
about them when you leave, on top of that camera's own list (zones.take_with_items).
"""

import json
import os
import time

from server.db import get_db
from server.llm import normalize_item

DEFAULT_CORE = ["wallet", "keys", "id card"]
ANY_ITEM = "anything"          # a camera's take-with wildcard: remind about any object on it
ONLINE_WINDOW_S = 30           # same as app.py / rules.py: heard from within this → online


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
    """A camera's reminder rule → (anything?, set of item names). take_with: JSON text or list."""
    tw = json.loads(take_with or "[]") if isinstance(take_with, str) else list(take_with or [])
    return ANY_ITEM in tw, set(core) | {i for i in tw if i != ANY_ITEM}


# ------------------------------------------------------------------ helpers
def place(name):
    """'desk' → 'the desk', 'cam3' → 'cam3' (reads naturally in "on the desk" / "on cam3")."""
    return name if name.lower().startswith("cam") else f"the {name}"


def frame_url(path):
    return f"/frames/{os.path.basename(path)}" if path else None


def cameras(db):
    """One entry per camera view: its name, online state and what it lists right now."""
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
    """User's word → the name the system uses ('key' → 'keys', 'id' → 'id card' if that's been seen)."""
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
    """The most recent moment any camera listed the item: (zone_id, ts, frame path)."""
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


# ------------------------------------------------------------------ dashboard: Items page
def all_items():
    """One row per item ever seen: where it is now or when it left, and whether it reminds you."""
    db = get_db()
    cams = cameras(db)
    core = get_core(db)
    rows = db.execute("""SELECT item,
                MAX(CASE WHEN type = 'item_added' THEN ts END) AS last_added,
                MAX(CASE WHEN type = 'item_removed' THEN ts END) AS last_removed,
                SUM(type = 'item_added') AS times_added, SUM(type = 'item_removed') AS times_removed
            FROM events WHERE item IS NOT NULL AND type IN ('item_added', 'item_removed')
            GROUP BY item""").fetchall()
    stats = {r["item"]: dict(r) for r in rows}
    for c in cams:
        for i in c["items"]:
            stats.setdefault(i, {"item": i, "last_added": c["state_ts"], "last_removed": None,
                                 "times_added": 0, "times_removed": 0})
    out = []
    for item, s in stats.items():
        here = []
        for c in cams:
            if item in c["items"]:
                added = _event(db, item, "item_added", c["zone_id"])
                here.append({"where": c["name"], "cam_id": c["cam_id"], "online": c["online"],
                             "since": added["ts"] if added else c["state_ts"], "frame_url": frame_url(c["frame_path"])})
        # Cameras that name this item in their reminder list (core counts everywhere). A camera set to
        # "anything" isn't listed here: it would tag every item and say nothing.
        reminds = [c["name"] for c in cams if item in reminders_for(c["take_with_items"], core)[1]]
        photo = here[0]["frame_url"] if here else None
        if not here:
            lv = _last_visible(db, item)
            photo = frame_url(lv["path"]) if lv else None
        out.append({**s, "here": here, "core": item in core, "reminds_on": reminds, "photo": photo,
                    "last_change": max(filter(None, [s["last_added"], s["last_removed"]]), default=0)})
    db.close()
    # On a camera now first (newest arrival first), then everything else by most recent change
    out.sort(key=lambda r: (not r["here"], -((r["here"][0]["since"] if r["here"] else r["last_change"]) or 0)))
    return {"items": out, "core": core}


def timeline(item, limit=100):
    db = get_db()
    rows = db.execute("""SELECT e.id, e.ts, e.type, e.notified, z.name AS where_name, f.path FROM events e
                         LEFT JOIN zones z ON z.id = e.zone_id LEFT JOIN frames f ON f.id = e.frame_id
                         WHERE e.item = ? AND e.type IN ('item_added', 'item_removed', 'forgotten_item')
                         ORDER BY e.ts DESC LIMIT ?""", (normalize_item(item), limit)).fetchall()
    db.close()
    return [{**{k: r[k] for k in ("id", "ts", "type", "notified")}, "where": r["where_name"],
             "frame_url": frame_url(r["path"])} for r in rows]
