"""SQLite state: account sessions, synced items, runs, events."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    name TEXT PRIMARY KEY,
    state TEXT NOT NULL DEFAULT 'unknown',
    detail TEXT NOT NULL DEFAULT '',
    trusted_since TEXT,
    last_check TEXT,
    last_ok TEXT,
    state_since TEXT
);
CREATE TABLE IF NOT EXISTS items (
    job TEXT NOT NULL,
    key TEXT NOT NULL,
    etag TEXT NOT NULL,
    path TEXT NOT NULL,
    size INTEGER NOT NULL,
    updated TEXT NOT NULL,
    PRIMARY KEY (job, key)
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job TEXT NOT NULL,
    started TEXT NOT NULL,
    finished TEXT,
    status TEXT NOT NULL,
    dry_run INTEGER NOT NULL DEFAULT 0,
    stats TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS runs_job ON runs (job, id DESC);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    level TEXT NOT NULL,
    scope TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    expires TEXT NOT NULL,
    remember INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS notif_log (
    key TEXT PRIMARY KEY,
    last_sent TEXT NOT NULL
);
"""


EVENT_DAYS = timedelta(days=90)  # older events are dropped


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds") if dt else None


def parse(ts: str | None) -> datetime | None:
    return datetime.fromisoformat(ts) if ts else None


class State:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.executescript(SCHEMA)
            cols = {r["name"] for r in self._db.execute("PRAGMA table_info(accounts)")}
            if "observed_lifetime_days" not in cols:  # added in 0.1.0
                self._db.execute("ALTER TABLE accounts ADD COLUMN observed_lifetime_days INTEGER")
            if "created" not in {r["name"] for r in self._db.execute("PRAGMA table_info(items)")}:
                # The capture date an item was filed under; NULL for items stored before it was kept.
                self._db.execute("ALTER TABLE items ADD COLUMN created TEXT")
            # A run still marked "running" belongs to a process that died.
            self._db.execute(
                "UPDATE runs SET status='interrupted', finished=? WHERE status='running'", (iso(utcnow()),)
            )
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur

    def _all(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    # --- accounts ---------------------------------------------------------
    def account(self, name: str) -> dict[str, Any]:
        rows = self._all("SELECT * FROM accounts WHERE name=?", (name,))
        if rows:
            return rows[0]
        self._exec("INSERT INTO accounts (name, state_since) VALUES (?, ?)", (name, iso(utcnow())))
        return self.account(name)

    def update_account(self, name: str, **fields: Any) -> None:
        self.account(name)
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE accounts SET {cols} WHERE name=?", (*fields.values(), name))

    # --- items ------------------------------------------------------------
    def item(self, job: str, key: str) -> dict[str, Any] | None:
        rows = self._all("SELECT * FROM items WHERE job=? AND key=?", (job, key))
        return rows[0] if rows else None

    def item_by_path(self, job: str, path: str) -> dict[str, Any] | None:
        rows = self._all("SELECT * FROM items WHERE job=? AND path=?", (job, path))
        return rows[0] if rows else None

    def items(self, job: str) -> dict[str, dict[str, Any]]:
        return {r["key"]: r for r in self._all("SELECT * FROM items WHERE job=?", (job,))}

    def put_item(self, job: str, key: str, etag: str, path: str, size: int, created: str | None = None) -> None:
        self._exec(
            "INSERT OR REPLACE INTO items (job, key, etag, path, size, updated, created) VALUES (?,?,?,?,?,?,?)",
            (job, key, etag, path, size, iso(utcnow()), created),
        )

    def asset_items(self, job: str, asset: str) -> list[dict[str, Any]]:
        """All files of one photo asset: its own key and "<asset>:<kind>" (';' follows ':')."""
        return self._all("SELECT * FROM items WHERE job=? AND (key=? OR (key > ? AND key < ?))",
                         (job, asset, asset + ":", asset + ";"))

    def move_item(self, job: str, key: str, path: str, created: str | None) -> None:
        self._exec("UPDATE items SET path=?, created=? WHERE job=? AND key=?", (path, created, job, key))

    def set_created(self, job: str, rows: list[tuple[str, str]]) -> None:
        """Note the capture date of many items at once: (key, created)."""
        if not rows:
            return
        with self._lock:
            self._db.executemany("UPDATE items SET created=? WHERE job=? AND key=?", [(c, job, k) for k, c in rows])
            self._db.commit()

    def delete_item(self, job: str, key: str) -> None:
        self._exec("DELETE FROM items WHERE job=? AND key=?", (job, key))

    def item_totals(self, job: str) -> dict[str, int]:
        r = self._all("SELECT COUNT(*) AS n, COALESCE(SUM(size),0) AS bytes FROM items WHERE job=?", (job,))[0]
        return {"count": r["n"], "bytes": r["bytes"]}

    # --- runs -------------------------------------------------------------
    def start_run(self, job: str, dry_run: bool = False, when: datetime | None = None) -> int:
        cur = self._exec(
            "INSERT INTO runs (job, started, status, dry_run) VALUES (?,?, 'running', ?)",
            (job, iso(when or utcnow()), int(dry_run)),
        )
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, status: str, stats: dict[str, Any], error: str = "",
                   when: datetime | None = None) -> None:
        self._exec(
            "UPDATE runs SET finished=?, status=?, stats=?, error=? WHERE id=?",
            (iso(when or utcnow()), status, json.dumps(stats), error, run_id),
        )

    def runs(self, job: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        if job:
            rows = self._all("SELECT * FROM runs WHERE job=? ORDER BY id DESC LIMIT ?", (job, limit))
        else:
            rows = self._all("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))
        for r in rows:
            r["stats"] = json.loads(r["stats"])
            r["dry_run"] = bool(r["dry_run"])
        return rows

    def runs_since(self, since: datetime) -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM runs WHERE started >= ? AND dry_run = 0 ORDER BY id", (iso(since),))
        for r in rows:
            r["stats"] = json.loads(r["stats"])
        return rows

    def clear_runs(self) -> None:
        """Forget past runs. Per job the latest run and the latest good one stay: the
        schedule, "last success" and the watchdog are read from them."""
        self._exec(
            "DELETE FROM runs WHERE status != 'running'"
            " AND id NOT IN (SELECT MAX(id) FROM runs GROUP BY job)"
            " AND id NOT IN (SELECT MAX(id) FROM runs WHERE dry_run = 0 AND status IN ('ok', 'partial') GROUP BY job, status)"
        )

    def last_run(self, job: str, status: str | None = None, include_dry: bool = True) -> dict[str, Any] | None:
        sql, args = "SELECT * FROM runs WHERE job=?", [job]
        if status:
            sql += " AND status=?"
            args.append(status)
        if not include_dry:
            sql += " AND dry_run=0"
        rows = self._all(sql + " ORDER BY id DESC LIMIT 1", tuple(args))
        if not rows:
            return None
        rows[0]["stats"] = json.loads(rows[0]["stats"])
        rows[0]["dry_run"] = bool(rows[0]["dry_run"])
        return rows[0]

    # --- events -----------------------------------------------------------
    def event(self, level: str, scope: str, message: str) -> None:
        self._exec(
            "INSERT INTO events (ts, level, scope, message) VALUES (?,?,?,?)",
            (iso(utcnow()), level, scope, message),
        )
        self._exec("DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - 2000")
        self._exec("DELETE FROM events WHERE ts < ?", (iso(utcnow() - EVENT_DAYS),))

    def clear_events(self) -> None:
        self._exec("DELETE FROM events")

    def events(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))

    # --- settings that are switched in the dashboard, not in the config file -----
    def setting(self, key: str, default: str = "") -> str:
        rows = self._all("SELECT value FROM settings WHERE key=?", (key,))
        return rows[0]["value"] if rows else default

    def set_setting(self, key: str, value: str) -> None:
        self._exec("INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)", (key, value))

    # --- dashboard sessions (kept as the hash of the cookie value) ---------
    def add_session(self, token: str, expires: datetime, remember: bool) -> None:
        self._exec("DELETE FROM sessions WHERE expires < ?", (iso(utcnow()),))
        self._exec("INSERT OR REPLACE INTO sessions (token, expires, remember) VALUES (?,?,?)",
                   (token, iso(expires), int(remember)))

    def session(self, token: str) -> dict[str, Any] | None:
        rows = self._all("SELECT * FROM sessions WHERE token=?", (token,))
        return rows[0] if rows else None

    def extend_session(self, token: str, expires: datetime) -> None:
        self._exec("UPDATE sessions SET expires=? WHERE token=?", (iso(expires), token))

    def delete_session(self, token: str) -> None:
        self._exec("DELETE FROM sessions WHERE token=?", (token,))

    def clear_sessions(self) -> None:
        self._exec("DELETE FROM sessions")

    # --- notification throttle --------------------------------------------
    def notif_last(self, key: str) -> datetime | None:
        rows = self._all("SELECT last_sent FROM notif_log WHERE key=?", (key,))
        return parse(rows[0]["last_sent"]) if rows else None

    def notif_mark(self, key: str, when: datetime) -> None:
        self._exec("INSERT OR REPLACE INTO notif_log (key, last_sent) VALUES (?,?)", (key, iso(when)))

    def notif_clear(self, prefix: str) -> None:
        self._exec("DELETE FROM notif_log WHERE key LIKE ?", (prefix + "%",))
