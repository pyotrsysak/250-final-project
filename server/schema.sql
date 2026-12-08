-- Portions of this file were written with assistance from Claude (Anthropic). Reviewed and tested by the team.

CREATE TABLE IF NOT EXISTS cameras (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    last_seen REAL,
    rssi INTEGER,
    captured INTEGER DEFAULT 0,   -- frames captured on the camera (from X-Captured or MQTT status)
    sent INTEGER DEFAULT 0,       -- frames actually sent (X-Sent). Bandwidth saved is 1 - sent/captured
    uptime INTEGER,
    heap INTEGER
);

CREATE TABLE IF NOT EXISTS zones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cam_id INTEGER NOT NULL,
    preset INTEGER DEFAULT 0,
    name TEXT NOT NULL,
    x REAL NOT NULL,
    y REAL NOT NULL,
    w REAL NOT NULL,
    h REAL NOT NULL,
    take_with_items TEXT DEFAULT '[]',
    calib_frame_id INTEGER,              -- calibration background frame, anything not in it counts as new
    FOREIGN KEY (cam_id) REFERENCES cameras(id)
);

CREATE TABLE IF NOT EXISTS frames (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cam_id INTEGER NOT NULL,
    preset INTEGER DEFAULT 0,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    person_present INTEGER DEFAULT 0,
    yolo_json TEXT DEFAULT '{}',
    FOREIGN KEY (cam_id) REFERENCES cameras(id)
);

CREATE TABLE IF NOT EXISTS baselines (
    zone_id INTEGER NOT NULL,
    frame_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (zone_id),
    FOREIGN KEY (zone_id) REFERENCES zones(id),
    FOREIGN KEY (frame_id) REFERENCES frames(id)
);

CREATE TABLE IF NOT EXISTS zone_states (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    zone_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    items TEXT DEFAULT '[]',
    frame_id INTEGER,
    FOREIGN KEY (zone_id) REFERENCES zones(id),
    FOREIGN KEY (frame_id) REFERENCES frames(id)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    type TEXT NOT NULL,
    zone_id INTEGER,
    item TEXT,
    frame_id INTEGER,
    details TEXT DEFAULT '{}',
    notified INTEGER DEFAULT 0,
    FOREIGN KEY (zone_id) REFERENCES zones(id),
    FOREIGN KEY (frame_id) REFERENCES frames(id)
);

CREATE TABLE IF NOT EXISTS metrics (
    ts REAL NOT NULL,
    name TEXT NOT NULL,
    value REAL NOT NULL
);

-- Indexes for the queries the dashboard and rules run all the time
CREATE INDEX IF NOT EXISTS idx_frames_cam_ts ON frames(cam_id, preset, ts);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_zone_states_zone_ts ON zone_states(zone_id, ts);
CREATE INDEX IF NOT EXISTS idx_metrics_name_ts ON metrics(name, ts);

-- Seed the 3 cameras
INSERT OR IGNORE INTO cameras (id, name) VALUES (1, 'cam1');
INSERT OR IGNORE INTO cameras (id, name) VALUES (2, 'cam2');
INSERT OR IGNORE INTO cameras (id, name) VALUES (3, 'cam3');

-- Small key/value settings, like 'home' which holds the lat/lon for the location geofence
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Labeled accuracy trials from tools/trials.py. Stores what the user did and what the system decided.
CREATE TABLE IF NOT EXISTS trials (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    cam_id      INTEGER,
    action      TEXT NOT NULL,        -- add | remove | none
    item        TEXT,                 -- item the user placed or removed, NULL for none
    correct     INTEGER NOT NULL,     -- 1 if the final state matches what the user did
    latency_s   REAL,                 -- seconds from pressing Enter until the state first matched
    detected    TEXT,                 -- JSON list of objects the system saw at the end of the trial
    spurious    TEXT,                 -- JSON list of item events that shouldn't have happened
    notes       TEXT
);
