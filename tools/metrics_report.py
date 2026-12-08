# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
"""Prints the measured numbers for the write-up, using the metrics, events and trials tables.

Usage:
  venv/bin/python tools/metrics_report.py              # all time
  venv/bin/python tools/metrics_report.py --hours 24   # last 24 h only
  venv/bin/python tools/metrics_report.py --md         # Markdown table to paste into the write-up

We report medians and p95 instead of means because one stuck Claude call (minutes long, when the
laptop was asleep) would throw off the average.
"""

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
from server.db import get_db, init_db      # noqa: E402


def pct(v, q):
    """Nearest-rank percentile of a sorted list."""
    return v[min(len(v) - 1, max(0, int(round(q * (len(v) - 1)))))] if v else None


def stats(vals):
    v = sorted(vals)
    return {"n": len(v), "median": pct(v, 0.5), "p95": pct(v, 0.95), "max": v[-1] if v else None}


def fmt_ms(x):
    if x is None:
        return "-"
    return f"{x:.0f} ms" if x < 1000 else f"{x / 1000:.2f} s"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hours", type=float, default=0, help="only the last N hours (default: all time)")
    ap.add_argument("--md", action="store_true", help="print a Markdown table")
    args = ap.parse_args()

    init_db()
    since = time.time() - args.hours * 3600 if args.hours > 0 else 0
    db = get_db()

    def series(name):
        return [r[0] for r in db.execute("SELECT value FROM metrics WHERE name=? AND ts>?", (name, since))]

    def count(name):
        return db.execute("SELECT COUNT(*) FROM metrics WHERE name=? AND ts>?", (name, since)).fetchone()[0]

    cams = [dict(r) for r in db.execute("SELECT id, name, captured, sent FROM cameras ORDER BY id")]
    captured = sum(c["captured"] or 0 for c in cams)
    sent = sum(c["sent"] or 0 for c in cams)
    frames = db.execute("SELECT COUNT(*) FROM frames WHERE ts>?", (since,)).fetchone()[0]
    kinds = dict(db.execute("SELECT kind, COUNT(*) FROM frames WHERE ts>? GROUP BY kind", (since,)).fetchall())
    events = dict(db.execute("SELECT type, COUNT(*) FROM events WHERE ts>? GROUP BY type", (since,)).fetchall())
    pushed = db.execute("SELECT COUNT(*) FROM events WHERE ts>? AND notified=1", (since,)).fetchone()[0]
    try:
        trials = [dict(r) for r in db.execute("SELECT * FROM trials WHERE ts>? ORDER BY ts", (since,))]
    except Exception:
        trials = []

    llm, yolo, alert = stats(series("llm_ms")), stats(series("yolo_ms")), stats(series("alert_latency_ms"))
    lag, snap = stats(series("pipeline_lag_ms")), stats(series("snap_latency_ms"))
    tin, tout = stats(series("llm_input_tokens")), stats(series("llm_output_tokens"))
    calls, failures, blocked = count("llm_calls"), count("llm_failures"), count("zone_occluded_llm")
    checked = count("zone_diff_frac")
    db.close()

    rows = [   # (what, value, how it was measured)
        ("Frames filtered on the cameras",
         f"{100 * (1 - sent / captured):.1f}% ({sent:,} sent / {captured:,} captured)" if captured else "-",
         "ESP32 counters since boot (X-Captured / X-Sent)"),
        ("Frames received by the server", f"{frames:,}", ", ".join(f"{k} {v}" for k, v in sorted(kinds.items()))),
        ("Still frames pixel-checked (zone gate)", f"{checked:,}", "96×72 gray diff vs last checked frame"),
        ("Sent to Claude", f"{calls:,}" + (f" ({100 * calls / checked:.0f}% of checked)" if checked else ""),
         f"{failures} failed, {blocked} answered 'hand in the way'"),
        ("Claude latency", f"median {fmt_ms(llm['median'])}, p95 {fmt_ms(llm['p95'])}", f"n={llm['n']}"),
        ("Claude tokens per call", f"in {tin['median'] or 0:.0f} / out {tout['median'] or 0:.0f} (median)",
         f"in p95 {tin['p95'] or 0:.0f}"),
        ("YOLOv8n per frame (laptop CPU/MPS)", f"median {fmt_ms(yolo['median'])}, p95 {fmt_ms(yolo['p95'])}",
         f"n={yolo['n']}"),
        ("Frame to processed lag", f"median {fmt_ms(lag['median'])}, p95 {fmt_ms(lag['p95'])}", "receive to YOLO done"),
        ("Alert latency (event to Telegram delivered)", f"median {fmt_ms(alert['median'])}, p95 {fmt_ms(alert['p95'])}",
         f"n={alert['n']}"),
        ("/snap round trip", f"median {fmt_ms(snap['median'])}", f"n={snap['n']}"),
        ("Events logged", f"{sum(events.values()):,}", ", ".join(f"{k} {v}" for k, v in sorted(events.items()))),
        ("Pushed to Telegram", f"{pushed:,}" + (f" ({100 * pushed / sum(events.values()):.0f}% of events)"
                                                 if events else ""), "rules + 5 min cooldown"),
    ]

    acc = []
    for act, label in (("add", "Item placed, then listed"), ("remove", "Item removed, then unlisted"),
                       ("none", "Hand in, no change, no event")):
        rs = [t for t in trials if t["action"] == act]
        if rs:
            ok = sum(t["correct"] for t in rs)
            lats = sorted(t["latency_s"] for t in rs if t["latency_s"] is not None)
            acc.append((label, f"{ok}/{len(rs)} ({100 * ok / len(rs):.0f}%)",
                        f"median detect {pct(lats, 0.5):.1f} s" if lats else ""))
    if trials:
        ok = sum(t["correct"] for t in trials)
        acc.append(("All trials", f"{ok}/{len(trials)} ({100 * ok / len(trials):.0f}%)", ""))

    window = f"last {args.hours:g} h" if args.hours > 0 else "all time"
    if args.md:
        print(f"| Measure ({window}) | Value | Notes |\n|---|---|---|")
        for r in rows + acc:
            print(f"| {r[0]} | {r[1]} | {r[2]} |")
    else:
        print(f"=== System metrics ({window}) ===")
        w = max(len(r[0]) for r in rows + acc)
        for r in rows:
            print(f"  {r[0]:<{w}}  {r[1]}" + (f"   [{r[2]}]" if r[2] else ""))
        print("\n=== Detection accuracy (tools/trials.py) ===")
        if not acc:
            print("  no trials yet: venv/bin/python tools/trials.py --cam 2 --n 30")
        for r in acc:
            print(f"  {r[0]:<{w}}  {r[1]}" + (f"   [{r[2]}]" if r[2] else ""))


if __name__ == "__main__":
    main()
