"""Run storage. SQLite locally behind a small repository class, so swapping
in Postgres later means replacing this one file, not the pipeline."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id TEXT UNIQUE,
    source TEXT NOT NULL,
    repo TEXT NOT NULL DEFAULT '',
    workflow TEXT NOT NULL DEFAULT '',
    github_run_id TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '',
    commit_sha TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL,
    confidence REAL NOT NULL,
    root_cause TEXT NOT NULL,
    suggested_fix TEXT NOT NULL,
    error_lines TEXT NOT NULL DEFAULT '[]',
    extract TEXT NOT NULL DEFAULT '',
    diagnosis_source TEXT NOT NULL DEFAULT 'rules',
    llm_input_tokens INTEGER NOT NULL DEFAULT 0,
    llm_output_tokens INTEGER NOT NULL DEFAULT 0,
    llm_estimated_tokens INTEGER NOT NULL DEFAULT 0,
    patch TEXT,
    patch_description TEXT,
    patch_status TEXT NOT NULL DEFAULT 'none',
    pr_status TEXT NOT NULL DEFAULT 'none',
    pr_url TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_created ON runs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_category ON runs(category);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER,
    channel TEXT NOT NULL,
    event TEXT NOT NULL,
    status TEXT NOT NULL,
    dedup_key TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notifications_created ON notifications(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_notifications_dedup ON notifications(dedup_key, event, channel);
-- One actual send (sent/dry-run) per run+event+channel, enforced by the
-- database too. Skipped/failed attempts are still recorded, and a failed
-- send stays retryable. (DROP+CREATE migrates DBs from the stricter index.)
DROP INDEX IF EXISTS idx_notifications_run_event_channel;
CREATE UNIQUE INDEX idx_notifications_run_event_channel
    ON notifications(run_id, event, channel)
    WHERE run_id IS NOT NULL AND status IN ('sent', 'dry_run');
"""

_NOTIFICATION_COLUMNS = [
    "id", "run_id", "channel", "event", "status", "dedup_key",
    "message", "detail", "created_at",
]

_COLUMNS = [
    "id", "delivery_id", "source", "repo", "workflow", "github_run_id", "branch",
    "commit_sha", "category", "confidence", "root_cause", "suggested_fix",
    "error_lines", "extract", "diagnosis_source", "llm_input_tokens",
    "llm_output_tokens", "llm_estimated_tokens", "patch", "patch_description",
    "patch_status", "pr_status", "pr_url", "created_at",
]


class RunRepository:
    def __init__(self, database_path: str):
        self.path = database_path
        if database_path != ":memory:":
            Path(database_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(database_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            # Lightweight migration for DBs created before token columns.
            existing = {row[1] for row in self._conn.execute("PRAGMA table_info(runs)")}
            for column in ("llm_input_tokens", "llm_output_tokens", "llm_estimated_tokens"):
                if column not in existing:
                    self._conn.execute(
                        f"ALTER TABLE runs ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
            self._conn.commit()

    def _row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = {key: row[key] for key in _COLUMNS}
        data["error_lines"] = json.loads(data["error_lines"] or "[]")
        return data

    def get_by_delivery(self, delivery_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE delivery_id = ?", (delivery_id,)
            ).fetchone()
        return self._row(row)

    def create(self, record: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Insert a run. Returns (run, created). A repeated webhook delivery
        id returns the existing run with created=False (idempotency)."""
        delivery_id = record.get("delivery_id")
        if delivery_id:
            existing = self.get_by_delivery(delivery_id)
            if existing:
                return existing, False
        record = dict(record)
        record.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        record["error_lines"] = json.dumps(record.get("error_lines", []))
        fields = [c for c in _COLUMNS if c != "id" and c in record]
        sql = f"INSERT INTO runs ({', '.join(fields)}) VALUES ({', '.join('?' for _ in fields)})"
        with self._lock:
            try:
                cursor = self._conn.execute(sql, [record[f] for f in fields])
                self._conn.commit()
            except sqlite3.IntegrityError:
                self._conn.rollback()
                if delivery_id:
                    existing = self.get_by_delivery(delivery_id)
                    if existing:
                        return existing, False
                raise
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (cursor.lastrowid,)).fetchone()
        result = self._row(row)
        assert result is not None
        return result, True

    def get(self, run_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return self._row(row)

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (max(1, min(limit, 200)),)
            ).fetchall()
        return [self._row(r) for r in rows if r is not None]  # type: ignore[misc]

    # --- notifications --------------------------------------------------
    def create_notification(self, record: dict[str, Any]) -> dict[str, Any] | None:
        """Record one notification attempt. Returns None if the
        run+event+channel unique index says it already happened."""
        record = dict(record)
        record.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        fields = [c for c in _NOTIFICATION_COLUMNS if c != "id" and c in record]
        sql = (f"INSERT INTO notifications ({', '.join(fields)}) "
               f"VALUES ({', '.join('?' for _ in fields)})")
        with self._lock:
            try:
                cursor = self._conn.execute(sql, [record[f] for f in fields])
                self._conn.commit()
            except sqlite3.IntegrityError:
                self._conn.rollback()
                return None
            row = self._conn.execute(
                "SELECT * FROM notifications WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
        return {key: row[key] for key in _NOTIFICATION_COLUMNS} if row else None

    def list_notifications(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM notifications ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        return [{key: row[key] for key in _NOTIFICATION_COLUMNS} for row in rows]

    def notification_exists(self, run_id: int, event: str, channel: str) -> bool:
        """True if this run+event was already actually sent (or dry-run)
        on this channel. Skipped/failed attempts do not count."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM notifications WHERE run_id = ? AND event = ? "
                "AND channel = ? AND status IN ('sent', 'dry_run')",
                (run_id, event, channel),
            ).fetchone()
        return row is not None

    def notification_event_exists(self, run_id: int, event: str) -> bool:
        """True if this run+event was actually sent/dry-run on any channel."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM notifications WHERE run_id = ? AND event = ? "
                "AND status IN ('sent', 'dry_run') LIMIT 1",
                (run_id, event),
            ).fetchone()
        return row is not None

    def notification_dedup_exists(
        self, dedup_key: str, event: str, channel: str
    ) -> bool:
        """True if a sent/dry-run notification exists for this dedup key
        (used to dedupe success messages per GitHub workflow run id)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM notifications WHERE dedup_key = ? AND event = ? "
                "AND channel = ? AND status IN ('sent', 'dry_run') LIMIT 1",
                (dedup_key, event, channel),
            ).fetchone()
        return row is not None

    def last_notification_at(
        self, dedup_key: str, event: str, channel: str
    ) -> datetime | None:
        """When a sent/dry-run notification with this dedup key last went
        out on this channel (for cooldown checks)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(created_at) FROM notifications WHERE dedup_key = ? "
                "AND event = ? AND channel = ? AND status IN ('sent', 'dry_run')",
                (dedup_key, event, channel),
            ).fetchone()
        if not row or not row[0]:
            return None
        return datetime.fromisoformat(row[0])

    def count_recent_failures(
        self, repo: str, workflow: str, category: str, *, since: datetime
    ) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM runs WHERE repo = ? AND workflow = ? "
                "AND category = ? AND created_at >= ?",
                (repo, workflow, category, since.isoformat()),
            ).fetchone()
        return int(row[0]) if row else 0

    def latest_failure(
        self, repo: str, workflow: str, branch: str = ""
    ) -> dict[str, Any] | None:
        """Most recent triaged failure for a repo+workflow (same branch
        when known) — used to send a 'green again' message on success."""
        with self._lock:
            if branch:
                row = self._conn.execute(
                    "SELECT * FROM runs WHERE repo = ? AND workflow = ? AND branch = ? "
                    "ORDER BY id DESC LIMIT 1",
                    (repo, workflow, branch),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM runs WHERE repo = ? AND workflow = ? "
                    "ORDER BY id DESC LIMIT 1",
                    (repo, workflow),
                ).fetchone()
        return self._row(row)

    def metrics(self) -> dict[str, Any]:
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
            by_category = {
                row[0]: row[1]
                for row in self._conn.execute("SELECT category, COUNT(*) FROM runs GROUP BY category")
            }
            patches = self._conn.execute(
                "SELECT COUNT(*) FROM runs WHERE patch IS NOT NULL AND patch != ''"
            ).fetchone()[0]
            token_row = self._conn.execute(
                "SELECT COALESCE(SUM(llm_input_tokens),0), COALESCE(SUM(llm_output_tokens),0),"
                " COALESCE(SUM(llm_estimated_tokens),0),"
                " SUM(CASE WHEN llm_estimated_tokens > 0 THEN 1 ELSE 0 END) FROM runs"
            ).fetchone()
            prs = self._conn.execute(
                "SELECT COUNT(*) FROM runs WHERE pr_status IN ('created', 'dry_run')"
            ).fetchone()[0]
            notifications = {
                row[0]: row[1]
                for row in self._conn.execute(
                    "SELECT status, COUNT(*) FROM notifications GROUP BY status")
            }
        diagnosed = total - by_category.get("unknown", 0)
        return {
            "total_runs": total,
            "by_category": by_category,
            "diagnosis_rate": round(diagnosed / total, 3) if total else 0.0,
            "fix_proposed_rate": round(patches / total, 3) if total else 0.0,
            "patches_proposed": patches,
            "prs_created_or_dry_run": prs,
            "llm_calls": token_row[3] or 0,
            "llm_input_tokens": token_row[0],
            "llm_output_tokens": token_row[1],
            "llm_estimated_tokens": token_row[2],
            "notifications_by_status": notifications,
        }
