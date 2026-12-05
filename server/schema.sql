-- Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.
-- SQLite schema for the "Did I Forget It?" home monitor. Timestamps are unix epoch seconds (REAL).

CREATE TABLE IF NOT EXISTS cameras (
    id          INTEGER PRIMARY KEY,          -- 1|2|3 (matches X-Cam-Id)
    name        TEXT,
    last_seen   REAL,
    rssi        INTEGER,
    status_json TEXT                          -- last MQTT status payload
);

CREATE TABLE IF NOT EXISTS zones (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    cam_id          INTEGER NOT NULL,
    preset          INTEGER,                  -- NULL for fixed cams; patrol preset index for cam 1
    name            TEXT NOT NULL,
    x REAL, y REAL, w REAL, h REAL,           -- normalized 0..1
    take_with_items TEXT DEFAULT '[]'         -- JSON list, e.g. ["keys","wallet"]
);

CREATE TABLE IF NOT EXISTS frames (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    cam_id         INTEGER NOT NULL,
    preset         INTEGER,
    ts             REAL NOT NULL,
    kind           TEXT,                      -- start|during|settled|snap|patrol
    seq            INTEGER,
    captured       INTEGER,                   -- device counter: frames captured
    sent           INTEGER,                   -- device counter: frames sent
    path           TEXT NOT NULL,
    person_present INTEGER,                   -- filled by YOLO (M2)
    yolo_json      TEXT,
    yolo_ms        REAL
);
CREATE INDEX IF NOT EXISTS idx_frames_cam_ts ON frames(cam_id, preset, ts);

CREATE TABLE IF NOT EXISTS baselines (
    zone_id  INTEGER PRIMARY KEY,             -- one LAST CLEAN baseline per zone
    frame_id INTEGER NOT NULL,
    ts       REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS zone_states (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    zone_id  INTEGER NOT NULL,
    ts       REAL NOT NULL,
    items    TEXT NOT NULL DEFAULT '[]',      -- JSON list of items present
    frame_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_zone_states_zone_ts ON zone_states(zone_id, ts);

CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       REAL NOT NULL,
    type     TEXT NOT NULL,   -- item_added,item_removed,person_entered,person_left,departure,forgotten_item,intrusion,battery_low,unplugged
    zone_id  INTEGER,
    item     TEXT,
    frame_id INTEGER,
    details  TEXT,            -- JSON
    notified INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS metrics (
    ts    REAL NOT NULL,
    name  TEXT NOT NULL,
    value REAL
);
CREATE INDEX IF NOT EXISTS idx_metrics_name_ts ON metrics(name, ts);
