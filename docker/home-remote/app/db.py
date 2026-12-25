import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime

SCHEMA = """
CREATE TABLE IF NOT EXISTS actions (
    id TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    output TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS pin_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    failures INTEGER NOT NULL DEFAULT 0,
    lockouts INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS alert_state (
    key TEXT PRIMARY KEY,
    armed INTEGER NOT NULL DEFAULT 0,
    bad_since REAL,
    is_open INTEGER NOT NULL DEFAULT 0,
    acked INTEGER NOT NULL DEFAULT 0,
    ref TEXT
);
"""


def iso(ts):
    if ts is None:
        return None
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


class Db:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.execute("PRAGMA journal_mode=WAL")

    def one(self, sql, args=()):
        with self.lock:
            row = self.conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def all(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def run(self, sql, args=()):
        with self.lock:
            self.conn.execute(sql, args)

    def new_action(self, action, target, now=None):
        aid = uuid.uuid4().hex
        self.run(
            "INSERT INTO actions (id, action, target, status, started_at) VALUES (?, ?, ?, 'running', ?)",
            (aid, action, target, now or time.time()),
        )
        return aid

    def finish_action(self, aid, status, output):
        self.run(
            "UPDATE actions SET status=?, finished_at=?, output=substr(?, -20000) WHERE id=?",
            (status, time.time(), output, aid),
        )

    def interrupt_running(self):
        self.run(
            "UPDATE actions SET status='interrupted', finished_at=?, output=output || ? WHERE status='running'",
            (time.time(), "\n앱 재시작으로 중단됨"),
        )
