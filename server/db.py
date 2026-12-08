# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

import sqlite3
import os
import time
from dotenv import load_dotenv

load_dotenv()

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
# Path is relative to the project root. Set DB_PATH in .env to use another DB, like a scratch one for testing.
DB_PATH = os.path.join(ROOT, os.getenv('DB_PATH', 'home_monitor.db'))
SCHEMA_PATH = os.path.join(os.path.dirname(__file__), 'schema.sql')


def get_db():
    """Returns a new SQLite connection where rows can be read by column name.

    Every call opens its own connection, so Flask threads and worker threads each get their own.
    WAL mode lets the dashboard read while the YOLO worker writes.
    """
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    """Creates the tables from schema.sql. Safe to run more than once."""
    conn = get_db()
    with open(SCHEMA_PATH, 'r') as f:
        conn.executescript(f.read())
    _migrate(conn)
    conn.close()
    print(f"[db] Initialized database at {os.path.abspath(DB_PATH)}")


# Columns we added later. CREATE TABLE IF NOT EXISTS won't add them to an old DB, so we add them here.
_ADDED_COLUMNS = [
    ("cameras", "captured", "INTEGER DEFAULT 0"),
    ("cameras", "sent", "INTEGER DEFAULT 0"),
    ("cameras", "uptime", "INTEGER"),
    ("cameras", "heap", "INTEGER"),
    ("zones", "calib_frame_id", "INTEGER"),   # the zone's empty background frame from calibration
]


def _migrate(conn):
    for table, col, decl in _ADDED_COLUMNS:
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
            if (table, col) == ("zones", "calib_frame_id"):
                # Old zones moving to calibration mode alert on anything new by default
                conn.execute("""UPDATE zones SET take_with_items='["anything"]'""")
    conn.commit()


def record_metric(name, value, ts=None, db=None):
    """Adds one metric sample, like record_metric('yolo_ms', 42.0)."""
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
