"""SQLite history of drive times, so 'normal' becomes YOUR normal over time."""

from __future__ import annotations

import json
import sqlite3
import statistics
import threading
from datetime import datetime, timedelta
from pathlib import Path


class Store:
    """One SQLite file shared by the checking loop and the web page; every query takes the lock."""

    def __init__(self, data_dir: str):
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        self.path = Path(data_dir) / "headsup.db"
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS samples (
                ts TEXT NOT NULL, place TEXT NOT NULL, weekend INTEGER NOT NULL,
                minute INTEGER NOT NULL, travel_s INTEGER NOT NULL, typical_s INTEGER
            );
            CREATE INDEX IF NOT EXISTS samples_place ON samples(place, weekend, minute);
            CREATE TABLE IF NOT EXISTS geocache (address TEXT PRIMARY KEY, lat REAL, lon REAL, label TEXT);
            CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS sent (
                ts TEXT NOT NULL, person TEXT, title TEXT, message TEXT,
                priority TEXT, ok INTEGER, kind TEXT
            );
            CREATE INDEX IF NOT EXISTS sent_ts ON sent(ts);
        """)
        self._lock = threading.RLock()
        self.db.commit()

    def _q(self, sql: str, args=(), many: bool = True) -> list:
        with self._lock:
            rows = self.db.execute(sql, args).fetchall() if many else [self.db.execute(sql, args).fetchone()]
            if not sql.lstrip().upper().startswith("SELECT"):
                self.db.commit()
            return rows

    # --- samples / baseline -------------------------------------------------
    def add_sample(self, when: datetime, place: str, travel_s: int, typical_s: int | None):
        self._q("INSERT INTO samples VALUES (?,?,?,?,?,?)",
                (when.isoformat(), place, int(when.weekday() >= 5), when.hour * 60 + when.minute, travel_s, typical_s))

    def my_normal(self, when: datetime, place: str, min_days: int = 5) -> int | None:
        """Median drive time for this place, same weekday/weekend, +/-15 min, last 6 weeks.

        Only one sample per day counts toward min_days, so a single bad morning
        can't masquerade as 'normal'."""
        minute = when.hour * 60 + when.minute
        since = (when - timedelta(weeks=6)).isoformat()
        today = when.date().isoformat()
        rows = self._q(
            "SELECT substr(ts,1,10), travel_s FROM samples WHERE place=? AND weekend=? "
            "AND minute BETWEEN ? AND ? AND ts >= ? AND substr(ts,1,10) < ?",
            (place, int(when.weekday() >= 5), minute - 15, minute + 15, since, today))
        if len({d for d, _ in rows}) < min_days:
            return None
        return int(statistics.median(t for _, t in rows))

    def last_typical(self, place: str) -> int | None:
        """Most recent typical (or actual) drive time for a route, as a starting guess."""
        row = self._q("SELECT COALESCE(typical_s, travel_s) FROM samples WHERE place=? ORDER BY ts DESC LIMIT 1",
                      (place,), many=False)[0]
        return int(row[0]) if row else None

    def history(self, place: str, now: datetime, days: int = 21) -> dict:
        """Drive times per day for the chart, plus the usual (median) time for each 5-minute slot."""
        since = (now - timedelta(days=days)).date().isoformat()
        rows = self._q("SELECT substr(ts,1,10), minute, travel_s FROM samples WHERE place=? AND ts >= ? ORDER BY ts",
                       (place, since))
        by_day: dict[str, list] = {}
        slots: dict[int, list] = {}
        today = now.date().isoformat()
        for day, minute, travel in rows:
            by_day.setdefault(day, []).append([minute, round(travel / 60, 1)])
            if day != today:
                slots.setdefault(minute // 5 * 5, []).append(travel)
        usual = [[m, round(statistics.median(v) / 60, 1)] for m, v in sorted(slots.items())]
        return {"days": [{"date": d, "points": p} for d, p in sorted(by_day.items())], "usual": usual}

    # --- notifications sent ----------------------------------------------------
    def log_sent(self, person: str, title: str, message: str, priority: str, ok: bool, kind: str):
        self._q("INSERT INTO sent VALUES (?,?,?,?,?,?,?)", (datetime.now().astimezone().isoformat(timespec="seconds"),
                                                            person, title, message, priority, int(ok), kind))

    def sent(self, limit: int = 100) -> list[dict]:
        rows = self._q("SELECT ts, person, title, message, priority, ok, kind FROM sent ORDER BY ts DESC LIMIT ?",
                       (max(1, min(500, limit)),))
        return [{"when": r[0], "person": r[1], "title": r[2], "message": r[3], "priority": r[4],
                 "ok": bool(r[5]), "kind": r[6]} for r in rows]

    # --- geocode cache -----------------------------------------------------
    def geocode_get(self, address: str):
        return self._q("SELECT lat, lon, label FROM geocache WHERE address=?", (address,), many=False)[0]

    def geocode_put(self, address: str, lat: float, lon: float, label: str):
        self._q("INSERT OR REPLACE INTO geocache VALUES (?,?,?,?)", (address, lat, lon, label))

    # --- small key/value state (alerts sent today etc.) -----------------------
    def get(self, k: str, default=None):
        row = self._q("SELECT v FROM kv WHERE k=?", (k,), many=False)[0]
        return json.loads(row[0]) if row else default

    def put(self, k: str, v):
        self._q("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, json.dumps(v)))

    def prune(self, today: str, keep_days: int = 120):
        """Drop old samples and any per-day state that isn't from today."""
        cutoff = (datetime.fromisoformat(today) - timedelta(days=keep_days)).isoformat()
        with self._lock:
            self._q("DELETE FROM samples WHERE ts < ?", (cutoff,))
            self._q("DELETE FROM kv WHERE k LIKE 'day:%' AND k NOT LIKE ?", (f"day:{today}:%",))
            self._q("DELETE FROM sent WHERE ts < ?", (cutoff,))
