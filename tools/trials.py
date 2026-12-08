# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
"""Labeled accuracy trials. You do something on a camera's surface and the script checks what the
system decided. Results are saved in the trials table, which tools/metrics_report.py reads.

Each trial is one of:
  add <item>     put the item down anywhere in view. Correct if the system lists it.
  remove <item>  take that item out of view. Correct if the system stops listing it.
  none           reach in, touch nothing, take your hand out. Correct if no item changes get logged.
                 This one tests false alarms from hands, shadows and lighting.

The script picks the actions at random but keeps them balanced, so we don't end up only testing the
easy cases. Press Enter once your hand is out of the picture. Then it waits for the system (a camera
frame about every 5 s, about 2 s for Claude, plus the 10 s confirmation look) and grades the final state.

Usage (server running, camera online and calibrated on the empty surface):
  venv/bin/python tools/trials.py --cam 2 --items keys,wallet,lighter,pen,airpods --n 30
  Keys during a trial: Enter = done, s = skip this one, q = quit (results so far are kept).
"""

import argparse
import json
import os
import random
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from server.db import get_db, init_db            # noqa: E402
from server.llm import normalize_item            # noqa: E402

DETECT_TIMEOUT_S = 35      # frame interval + Claude + confirmation look, plus some margin
SETTLE_S = 13              # after a detection, wait for the confirmation look before grading
NONE_WINDOW_S = 25         # how long "none" trials watch for false item events


def zone_for(cam_id):
    db = get_db()
    z = db.execute("SELECT * FROM zones WHERE cam_id=? AND preset=0", (cam_id,)).fetchone()
    cam = db.execute("SELECT * FROM cameras WHERE id=?", (cam_id,)).fetchone()
    db.close()
    return (dict(z) if z else None), (dict(cam) if cam else None)


def state(zone_id):
    db = get_db()
    r = db.execute("SELECT ts, items FROM zone_states WHERE zone_id=? ORDER BY ts DESC LIMIT 1", (zone_id,)).fetchone()
    db.close()
    return (r["ts"], json.loads(r["items"])) if r else (0, [])


def item_events(zone_id, since):
    db = get_db()
    rows = db.execute("SELECT ts, type, item FROM events WHERE zone_id=? AND ts>? AND type IN "
                      "('item_added','item_removed') ORDER BY ts", (zone_id, since)).fetchall()
    db.close()
    return [dict(r) for r in rows]


def wait_key(prompt):
    ans = input(prompt).strip().lower()
    return ans[:1] if ans else ""


def run_trial(zone, action, item):
    """Runs one trial and returns a row for the trials table. Returns None if skipped and raises
    KeyboardInterrupt on quit."""
    what = {"add": f"PUT the {item} down in view of {zone['name']}",
            "remove": f"TAKE the {item} out of view of {zone['name']}",
            "none": f"REACH IN over {zone['name']}, touch nothing, take your hand out"}[action]
    key = wait_key(f"\n  Next: {what}, then press Enter (s = skip, q = quit): ")
    if key == "q":
        raise KeyboardInterrupt
    if key == "s":
        print("    skipped")
        return None
    t0 = time.time()

    if action == "none":
        print(f"    watching for {NONE_WINDOW_S} s...", end="", flush=True)
        time.sleep(NONE_WINDOW_S)
        ev = item_events(zone["id"], t0 - 1)
        _, items = state(zone["id"])
        ok = not ev
        print(" ok: no false alarm" if ok else f" wrong, it reported: {[(e['type'], e['item']) for e in ev]}")
        return {"correct": int(ok), "latency_s": None, "detected": items,
                "spurious": [f"{e['type']}:{e['item']}" for e in ev]}

    want = normalize_item(item)
    matches = (lambda items: want in items) if action == "add" else (lambda items: want not in items)
    latency = None
    print("    waiting for the system...", end="", flush=True)
    while time.time() - t0 < DETECT_TIMEOUT_S:
        ts, items = state(zone["id"])
        if ts > t0 - 1 and matches(items):
            latency = ts - t0
            break
        time.sleep(0.5)
    if latency is not None:
        print(f" detected in {latency:.1f} s; confirming...", end="", flush=True)
        time.sleep(SETTLE_S)          # the confirmation look can still change the answer, so grade the final state
    _, items = state(zone["id"])
    ok = matches(items)
    other = [e for e in item_events(zone["id"], t0 - 1) if normalize_item(e["item"]) != want]
    print(f" {'ok' if ok else 'wrong'}: system now lists: {items or 'nothing'}"
          + (f" (also logged: {[(e['type'], e['item']) for e in other]})" if other else ""))
    return {"correct": int(ok), "latency_s": round(latency, 2) if (ok and latency is not None) else None,
            "detected": items, "spurious": [f"{e['type']}:{e['item']}" for e in other]}


def plan_next(on_surface, items, rng):
    """Picks the next action at random, about 40% add, 40% remove and 20% none. It only picks add if
    an item is off the surface and remove if one is on it."""
    off = [i for i in items if i not in on_surface]
    choices = (["add"] * 4 if off else []) + (["remove"] * 4 if on_surface else []) + ["none"] * 2
    action = rng.choice(choices)
    if action == "add":
        return action, rng.choice(off)
    if action == "remove":
        return action, rng.choice(sorted(on_surface))
    return action, None


def summary(cam_id, since):
    db = get_db()
    rows = [dict(r) for r in db.execute("SELECT * FROM trials WHERE cam_id=? AND ts>=? ORDER BY ts",
                                        (cam_id, since)).fetchall()]
    db.close()
    if not rows:
        print("\nNo trials recorded.")
        return
    print(f"\n=== {len(rows)} trials on cam {cam_id} ===")
    for act in ("add", "remove", "none"):
        rs = [r for r in rows if r["action"] == act]
        if not rs:
            continue
        ok = sum(r["correct"] for r in rs)
        lats = sorted(r["latency_s"] for r in rs if r["latency_s"] is not None)
        med = f", median detect {lats[len(lats) // 2]:.1f} s" if lats else ""
        print(f"  {act:<7} {ok}/{len(rs)} correct ({100 * ok / len(rs):.0f}%){med}")
    ok = sum(r["correct"] for r in rows)
    print(f"  overall {ok}/{len(rows)} ({100 * ok / len(rows):.0f}%)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cam", type=int, required=True)
    ap.add_argument("--items", default="keys,wallet,lighter,pen,airpods case",
                    help="comma-separated items you have at hand")
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--notes", default="", help="saved with every trial (e.g. 'gray board, lamp on')")
    args = ap.parse_args()

    init_db()   # adds the trials table if the DB is older than it
    zone, cam = zone_for(args.cam)
    if not zone or not cam:
        sys.exit(f"Camera {args.cam} has no data yet: is it running?")
    if not cam["last_seen"] or time.time() - cam["last_seen"] > 30:
        sys.exit(f"Camera {args.cam} is offline (last seen {time.ctime(cam['last_seen'] or 0)}).")
    if not zone.get("calib_frame_id"):
        sys.exit("Camera isn't calibrated: clear the surface and press Calibrate on the dashboard first.")

    items = [normalize_item(i) for i in args.items.split(",") if i.strip()]
    _, now_items = state(zone["id"])
    on_surface = {i for i in items if i in now_items}
    rng = random.Random(args.seed)
    t_start = time.time()
    print(f"Trials on '{zone['name']}' (cam {args.cam}). Items: {', '.join(items)}.")
    print(f"Currently listed: {now_items or 'nothing'}. Keep your hands out of view between trials.")

    done = 0
    try:
        while done < args.n:
            action, item = plan_next(on_surface, items, rng)
            print(f"\nTrial {done + 1}/{args.n}: {action}{' ' + item if item else ''}")
            res = run_trial(zone, action, item)
            if res is None:
                continue
            db = get_db()
            db.execute("INSERT INTO trials (ts, cam_id, action, item, correct, latency_s, detected, spurious, notes) "
                       "VALUES (?,?,?,?,?,?,?,?,?)",
                       (time.time(), args.cam, action, item, res["correct"], res["latency_s"],
                        json.dumps(res["detected"]), json.dumps(res["spurious"]), args.notes))
            db.commit()
            db.close()
            done += 1
            if action == "add":
                on_surface.add(item)       # track what's really on the surface, no matter what the system thought
            elif action == "remove":
                on_surface.discard(item)
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")
    summary(args.cam, t_start)


if __name__ == "__main__":
    main()
