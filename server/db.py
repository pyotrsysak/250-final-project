# Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
"""Tiny SQLite helper. One short-lived connection per call keeps it thread-safe
(Flask, MQTT and the Telegram bot all touch the DB from different threads)."""
import json
import os
import sqlite3
import time
from contextlib import contextmanager

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA_DIR = os.path.join(ROOT, os.getenv("DATA_DIR", "data"))
DB_PATH = os.path.join(ROOT, os.getenv("DB_PATH", "data/home.db"))


@contextmanager
def conn():
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with open(os.path.join(HERE, "schema.sql")) as f, conn() as c:
        c.execute("PRAGMA journal_mode=WAL")  # readers don't block the writer
        c.executescript(f.read())


def query(sql, args=()):
    with conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def execute(sql, args=()):
    with conn() as c:
        return c.execute(sql, args).lastrowid


def add_metric(name, value, ts=None):
    execute("INSERT INTO metrics(ts,name,value) VALUES (?,?,?)", (ts or time.time(), name, value))


def add_event(type_, zone_id=None, item=None, frame_id=None, details=None, ts=None):
    return execute(
        "INSERT INTO events(ts,type,zone_id,item,frame_id,details) VALUES (?,?,?,?,?,?)",
        (ts or time.time(), type_, zone_id, item, frame_id, json.dumps(details or {})),
    )
