"""SQLite task store at <workspace>/tasks.db."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,
    prompt TEXT NOT NULL,
    result TEXT
)
"""


class TaskStore:
    def __init__(self, workspace_dir: Path):
        self.workspace = Path(workspace_dir)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.path = self.workspace / "tasks.db"
        with self._conn() as c:
            c.execute(SCHEMA)

    def _conn(self):
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        return c

    def create(self, prompt: str) -> int:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO tasks (created_at, status, prompt, result) VALUES (?, 'running', ?, NULL)",
                (now, prompt),
            )
            return cur.lastrowid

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
