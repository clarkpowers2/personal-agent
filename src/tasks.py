"""SQLite task store at <workspace>/tasks.db."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

# Statuses used by the queue/worker. "running" is also set by `run`, which may in
# addition record max_steps, stopped, error or interrupted.
QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
REFUSED = "refused"
NEEDS_APPROVAL = "needs_approval"

# Result of a failed desktop task while DESKTOP_ENABLED is false.
DESKTOP_DISABLED = "desktop disabled"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,
    prompt TEXT NOT NULL,
    result TEXT,
    target TEXT NOT NULL DEFAULT 'browser',
    connectors TEXT NOT NULL DEFAULT '[]'
)
"""
# Columns added since the first release: name -> definition.
ADDED_COLUMNS = {
    "target": "TEXT NOT NULL DEFAULT 'browser'",
    "connectors": "TEXT NOT NULL DEFAULT '[]'",
}


class TaskStore:
    def __init__(self, workspace_dir: Path, default_target: str = "browser",
                 default_connectors=()):
        self.default_target = default_target
        self.default_connectors = tuple(default_connectors)
        self.workspace = Path(workspace_dir)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.path = self.workspace / "tasks.db"
        with self._conn() as c:
            c.execute(SCHEMA)
        self._add_missing_columns()

    def _conn(self):
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        return c

    def _add_missing_columns(self) -> None:
        """Upgrade a database created by an earlier version."""
        with self._conn() as c:
            present = {r["name"] for r in c.execute("PRAGMA table_info(tasks)")}
            for name, definition in ADDED_COLUMNS.items():
                if name in present:
                    continue
                try:
                    c.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e):  # another process added it first
                        raise

    def create(self, prompt: str, status: str = RUNNING, target: str | None = None,
               connectors=None) -> int:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO tasks (created_at, status, prompt, result, target, connectors) "
                "VALUES (?, ?, ?, NULL, ?, ?)",
                (now, status, prompt, target or self.default_target,
                 json.dumps(list(self.default_connectors if connectors is None else connectors))),
            )
            return cur.lastrowid

    def claim_next_task(self):
        """Atomically move the oldest queued task to "running" and return it, or None."""
        c = self._conn()
        try:
            c.isolation_level = None  # explicit transaction control
            # IMMEDIATE takes the write lock before the SELECT, so two workers
            # can never pick the same row.
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT id FROM tasks WHERE status=? ORDER BY id LIMIT 1", (QUEUED,)
            ).fetchone()
            if row is not None:
                c.execute("UPDATE tasks SET status=? WHERE id=?", (RUNNING, row["id"]))
                row = c.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()
            c.execute("COMMIT")
            return row
        finally:
            c.close()  # closing rolls back anything left uncommitted

    def finish(self, task_id: int, status: str, result: str | None) -> None:
        with self._conn() as c:
            c.execute("UPDATE tasks SET status=?, result=? WHERE id=?", (status, result, task_id))

    def get(self, task_id: int):
        with self._conn() as c:
            return c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()

    def list(self):
        with self._conn() as c:
            return c.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()

    def task_dir(self, task_id: int) -> Path:
        d = self.workspace / "tasks" / str(task_id)
        d.mkdir(parents=True, exist_ok=True)
        return d
