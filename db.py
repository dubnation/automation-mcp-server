"""SQLite storage: automations, runs, events. State survives restarts."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS automations (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    next_run_at TEXT NOT NULL,
    fired_at TEXT,
    last_error TEXT,
    last_value TEXT,
    last_run_at TEXT,
    last_condition_met INTEGER,
    consecutive_errors INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    automation_id TEXT NOT NULL,
    ran_at TEXT NOT NULL,
    raw_text TEXT,
    parsed_value TEXT,
    condition_met INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_automation ON runs(automation_id, id DESC);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    automation_id TEXT NOT NULL,
    type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    notified INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_events_automation ON events(automation_id, created_at DESC);
"""


def _now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).isoformat(timespec="seconds").replace("+00:00", "Z")


def _iso_key(dt: datetime) -> str:
    """ISO string safe for lexicographic date comparison."""
    return (
        dt.astimezone(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


class Database:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        with self._lock:
            self._conn.executescript(_SCHEMA)
            # Light migration: add columns introduced after v0.1 for existing DBs.
            columns = {r[1] for r in self._conn.execute("PRAGMA table_info(automations)")}
            if "consecutive_errors" not in columns:
                self._conn.execute(
                    "ALTER TABLE automations ADD COLUMN consecutive_errors INTEGER NOT NULL DEFAULT 0"
                )
            self._conn.commit()

    # -- automations -------------------------------------------------------

    def create_automation(self, name: str, spec: dict, expires_at: str, next_run_at: str) -> str:
        automation_id = uuid.uuid4().hex[:12]
        with self._lock:
            self._conn.execute(
                "INSERT INTO automations "
                "(id, name, spec_json, status, created_at, expires_at, next_run_at, last_condition_met) "
                "VALUES (?, ?, ?, 'active', ?, ?, ?, NULL)",
                (automation_id, name, json.dumps(spec), _now_iso(), expires_at, next_run_at),
            )
            self._conn.commit()
        return automation_id

    def get_automation(self, automation_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM automations WHERE id = ?", (automation_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_automations(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM automations ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def active_count(self) -> int:
        with self._lock:
            return int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM automations WHERE status = 'active'"
                ).fetchone()[0]
            )

    def due_automations(self, now_iso: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM automations WHERE status = 'active' AND next_run_at <= ? ORDER BY next_run_at",
                (now_iso,),
            ).fetchall()
        return [dict(r) for r in rows]

    def expired_automations(self, now_iso: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM automations WHERE status = 'active' AND expires_at <= ?",
                (now_iso,),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_automation(
        self,
        automation_id: str,
        *,
        status: str | None = None,
        next_run_at: str | None = None,
        last_error: str | None = None,
        last_value: str | None = None,
        last_run_at: str | None = None,
        last_condition_met: bool | None = None,
        consecutive_errors: int | None = None,
        fired_at: str | None = None,
    ) -> None:
        sets, values = [], []
        for column, value in (
            ("status", status),
            ("next_run_at", next_run_at),
            ("last_error", last_error),
            ("last_value", last_value),
            ("last_run_at", last_run_at),
            ("last_condition_met", None if last_condition_met is None else int(last_condition_met)),
            ("consecutive_errors", None if consecutive_errors is None else int(consecutive_errors)),
            ("fired_at", fired_at),
        ):
            if value is not None:
                sets.append(f"{column} = ?")
                values.append(value)
        if sets:
            values.append(automation_id)
            with self._lock:
                self._conn.execute(f"UPDATE automations SET {', '.join(sets)} WHERE id = ?", values)
                self._conn.commit()

    def delete_automation(self, automation_id: str) -> bool:
        with self._lock:
            cursor = self._conn.execute("DELETE FROM automations WHERE id = ?", (automation_id,))
            self._conn.execute("DELETE FROM runs WHERE automation_id = ?", (automation_id,))
            self._conn.execute("DELETE FROM events WHERE automation_id = ?", (automation_id,))
            self._conn.commit()
        return cursor.rowcount > 0

    def run_count(self, automation_id: str) -> int:
        with self._lock:
            return int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM runs WHERE automation_id = ?", (automation_id,)
                ).fetchone()[0]
            )

    def latest_run(self, automation_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE automation_id = ? ORDER BY id DESC LIMIT 1",
                (automation_id,),
            ).fetchone()
        return dict(row) if row else None

    def add_run(
        self,
        automation_id: str,
        ran_at: str,
        raw_text: str,
        parsed_value: str,
        condition_met: bool | None,
        error: str | None,
        *,
        max_runs: int = 20,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO runs (automation_id, ran_at, raw_text, parsed_value, condition_met, error) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (automation_id, ran_at, raw_text, parsed_value,
                 None if condition_met is None else int(condition_met), error),
            )
            self._conn.execute(
                "DELETE FROM runs WHERE automation_id = ? AND id NOT IN ("
                "SELECT id FROM runs WHERE automation_id = ? ORDER BY id DESC LIMIT ?)",
                (automation_id, automation_id, max_runs),
            )
            self._conn.commit()

    # -- events ------------------------------------------------------------

    def add_event(self, automation_id: str, event_type: str, payload: dict, created_at: str) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO events (automation_id, type, payload_json, created_at, notified) "
                "VALUES (?, ?, ?, ?, 0)",
                (automation_id, event_type, json.dumps(payload), created_at),
            )
            self._conn.commit()
        return int(cursor.lastrowid)

    def mark_event_notified(self, event_id: int) -> None:
        with self._lock:
            self._conn.execute("UPDATE events SET notified = 1 WHERE id = ?", (event_id,))
            self._conn.commit()

    def unnotified_events(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE notified = 0 ORDER BY id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def events_for_automation(self, automation_id: str, limit: int = 5) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE automation_id = ? ORDER BY id DESC LIMIT ?",
                (automation_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def event_count_since(self, automation_id: str, since_iso: str) -> int:
        with self._lock:
            return int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM events WHERE automation_id = ? AND created_at >= ?",
                    (automation_id, since_iso),
                ).fetchone()[0]
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
