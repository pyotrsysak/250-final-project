# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

import sqlite3
import os
import time
from dotenv import load_dotenv

load_dotenv()

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
# Relative paths are from the project root; override with DB_PATH in .env (e.g. a scratch DB for testing)
DB_PATH = os.path.join(ROOT, os.getenv('DB_PATH', 'home_monitor.db'))
SCHEMA_PATH = os.path.join(os.path.dirname(__file__), 'schema.sql')


def get_db():
    """Return a new SQLite connection with row factory.

    One connection per call (Flask threads + worker threads each get their own).
    WAL mode lets the dashboard read while the YOLO worker writes.
    """
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    """Initialize the database from schema.sql (idempotent)."""
    conn = get_db()
    with open(SCHEMA_PATH, 'r') as f:
        conn.executescript(f.read())
    _migrate(conn)
    conn.close()
    print(f"[db] Initialized database at {os.path.abspath(DB_PATH)}")


# Columns added after M0. CREATE TABLE IF NOT EXISTS won't add them to an old DB, so do it here.
_ADDED_COLUMNS = [
    ("cameras", "captured", "INTEGER DEFAULT 0"),
    ("cameras", "sent", "INTEGER DEFAULT 0"),
    ("cameras", "uptime", "INTEGER"),
    ("cameras", "heap", "INTEGER"),
    ("zones", "calib_frame_id", "INTEGER"),   # the calibrated (empty) background frame of the zone
]


def _migrate(conn):
    for table, col, decl in _ADDED_COLUMNS:
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
            if (table, col) == ("zones", "calib_frame_id"):
                # Switching to the calibration model: existing zones alert on anything new by default
                conn.execute("""UPDATE zones SET take_with_items='["anything"]'""")
    conn.commit()


def record_metric(name, value, ts=None, db=None):
    """Append one metric sample, e.g. record_metric('yolo_ms', 42.0)."""
    own = db is None
    if own:
        db = get_db()
    db.execute("INSERT INTO metrics (ts, name, value) VALUES (?, ?, ?)",
               (ts or time.time(), name, float(value)))
    if own:
        db.commit()
        db.close()


if __name__ == '__main__':
    init_db()
