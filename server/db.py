# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

import sqlite3
import os

DB_PATH = os.path.join(os.path.dirname(__file__), '..', 'home_monitor.db')
SCHEMA_PATH = os.path.join(os.path.dirname(__file__), 'schema.sql')


def get_db():
    """Return a new SQLite connection with row factory."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    """Initialize the database from schema.sql."""
    conn = get_db()
    with open(SCHEMA_PATH, 'r') as f:
        conn.executescript(f.read())
    conn.close()
    print(f"[db] Initialized database at {DB_PATH}")


if __name__ == '__main__':
    init_db()
