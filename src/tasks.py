"""SQLite task store at <workspace>/tasks.db."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .audit import valid_audit

# Statuses used by the queue/worker. "running" is also set by `run`, which may in
# addition record max_steps, stopped, error or interrupted.
QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
REFUSED = "refused"
NEEDS_APPROVAL = "needs_approval"
WAITING_APPROVAL = "waiting_approval"  # console mode: a running task awaiting a decision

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
    connectors TEXT NOT NULL DEFAULT '[]',
    approval_id INTEGER NOT NULL DEFAULT 0,
    approval_action TEXT,
    approval_decision TEXT,
    approval_expires REAL,
    stop_requested INTEGER NOT NULL DEFAULT 0,
    origin TEXT NOT NULL DEFAULT '',
    tg_progress TEXT NOT NULL DEFAULT '',
    tg_shot TEXT NOT NULL DEFAULT '',
    tg_approval INTEGER NOT NULL DEFAULT 0,
    approval_risky INTEGER NOT NULL DEFAULT 0,
    approval_audit TEXT,
    persona TEXT NOT NULL DEFAULT ''
)
"""
# Columns added since the first release: name -> definition.
ADDED_COLUMNS = {
    "target": "TEXT NOT NULL DEFAULT 'browser'",
    "connectors": "TEXT NOT NULL DEFAULT '[]'",
    "approval_id": "INTEGER NOT NULL DEFAULT 0",
    "approval_action": "TEXT",
    "approval_decision": "TEXT",
    "approval_expires": "REAL",
    "stop_requested": "INTEGER NOT NULL DEFAULT 0",
    "origin": "TEXT NOT NULL DEFAULT ''",          # "telegram" if submitted from the chat
    "tg_progress": "TEXT NOT NULL DEFAULT ''",     # "" -> "text" -> "done" (result reported)
    "tg_shot": "TEXT NOT NULL DEFAULT ''",         # last screenshot sent to the chat
    "tg_approval": "INTEGER NOT NULL DEFAULT 0",   # last approval whose card was sent
    "approval_risky": "INTEGER NOT NULL DEFAULT 0",  # 1: needs a second confirmation tap
    "approval_audit": "TEXT",                      # JSON record of who decided, and how
    "persona": "TEXT NOT NULL DEFAULT ''",         # persona name for this task only, or ""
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
               connectors=None, origin: str = "", persona: str = "") -> int:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO tasks (created_at, status, prompt, result, target, connectors, "
                "origin, persona) VALUES (?, ?, ?, NULL, ?, ?, ?, ?)",
                (now, status, prompt, target or self.default_target,
                 json.dumps(list(self.default_connectors if connectors is None else connectors)),
                 origin, persona),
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

    # --- what the Telegram channel still has to send ----------------------------
    def waiting_for_card(self):
        """Tasks waiting for an answer whose approval card has not been sent."""
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM tasks WHERE status=? AND approval_decision IS NULL "
                "AND approval_id != tg_approval", (WAITING_APPROVAL,)).fetchall()

    def finished_to_report(self):
        """Finished tasks submitted from the chat whose result is not fully sent."""
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM tasks WHERE origin='telegram' AND tg_progress != 'done' "
                "AND status NOT IN (?, ?, ?) ORDER BY id", (QUEUED, RUNNING, WAITING_APPROVAL)
            ).fetchall()

    def set_card_sent(self, task_id: int, approval_id: int) -> None:
        with self._conn() as c:
            c.execute("UPDATE tasks SET tg_approval=? WHERE id=?", (approval_id, task_id))

    def set_report(self, task_id: int, progress: str, shot: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE tasks SET tg_progress=?, tg_shot=? WHERE id=?",
                      (progress, shot, task_id))

    # --- approvals and stop requests (console) --------------------------------
    def request_approval(self, task_id: int, action: str, expires: float,
                         risky: bool = False) -> int:
        """Mark a running task as waiting and return the number of this request."""
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET status=?, approval_id=approval_id+1, approval_action=?, "
                "approval_decision=NULL, approval_audit=NULL, approval_risky=?, "
                "approval_expires=? WHERE id=? AND status=?",
                (WAITING_APPROVAL, action, int(risky), expires, task_id, RUNNING))
            row = c.execute("SELECT status, approval_id FROM tasks WHERE id=?",
                            (task_id,)).fetchone()
        if row is None or row["status"] != WAITING_APPROVAL:
            raise RuntimeError(f"task {task_id} is not running; cannot ask for approval")
        return row["approval_id"]

    def decide(self, task_id: int, decision: str, approval_id: int | None, audit: dict) -> bool:
        """Record the owner's answer with its audit record, in one step.

        False unless that request is open and unanswered, and the record is complete.
        """
        if decision not in ("allow", "deny") or not valid_audit(audit):
            return False
        with self._conn() as c:
            return c.execute(
                "UPDATE tasks SET approval_decision=?, approval_audit=? WHERE id=? AND status=? "
                "AND approval_decision IS NULL AND approval_expires > ? "
                "AND approval_id = COALESCE(?, approval_id)",
                (decision, json.dumps(audit), task_id, WAITING_APPROVAL, time.time(),
                 approval_id)).rowcount == 1

    def approval_audit(self, task_id: int):
        """The stored audit record (a dict), or None if there is none or it is unreadable."""
        with self._conn() as c:
            row = c.execute("SELECT approval_audit FROM tasks WHERE id=?", (task_id,)).fetchone()
        try:
            return json.loads(row["approval_audit"]) if row and row["approval_audit"] else None
        except ValueError:
            return None

    def approval_decision(self, task_id: int, number: int) -> str | None:
        with self._conn() as c:
            row = c.execute("SELECT approval_decision FROM tasks WHERE id=? AND approval_id=?",
                            (task_id, number)).fetchone()
        return row["approval_decision"] if row else None

    def close_approval(self, task_id: int, number: int) -> str | None:
        """Stop waiting: set the task running again and return the decision, if any."""
        c = self._conn()
        try:
            c.isolation_level = None
            c.execute("BEGIN IMMEDIATE")  # no answer can slip in between read and update
            row = c.execute(
                "SELECT approval_decision FROM tasks WHERE id=? AND approval_id=? AND status=?",
                (task_id, number, WAITING_APPROVAL)).fetchone()
            if row is not None:
                c.execute("UPDATE tasks SET status=? WHERE id=?", (RUNNING, task_id))
            c.execute("COMMIT")
            return row["approval_decision"] if row else None
        finally:
            c.close()

    def request_stop(self, task_id: int) -> bool:
        with self._conn() as c:
            return c.execute(
                "UPDATE tasks SET stop_requested=1 WHERE id=? AND status IN (?, ?)",
                (task_id, RUNNING, WAITING_APPROVAL)).rowcount == 1

    def stop_requested(self, task_id: int) -> bool:
        with self._conn() as c:
            row = c.execute("SELECT stop_requested FROM tasks WHERE id=?", (task_id,)).fetchone()
        return bool(row and row["stop_requested"])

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


MEMORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('telegram', 'cli')),
    pinned INTEGER NOT NULL DEFAULT 0
)
"""


class MemoryRows:
    """The memory table in the same database. Rows only: the rules are in memory.py."""

    def __init__(self, workspace_dir: Path):
        workspace = Path(workspace_dir)
        workspace.mkdir(parents=True, exist_ok=True)
        self.path = workspace / "tasks.db"
        self._run(MEMORY_SCHEMA)

    def _run(self, sql: str, values=()):
        """Run one statement and return (rows, new row id, rows changed)."""
        with closing(sqlite3.connect(self.path)) as c:
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA secure_delete=ON")  # a forgotten item is overwritten on disk
            with c:
                cur = c.execute(sql, values)
                return cur.fetchall(), cur.lastrowid, cur.rowcount

    def insert(self, text: str, created_at: str, source: str) -> int:
        return self._run("INSERT INTO memory (text, created_at, source) VALUES (?, ?, ?)",
                         (text, created_at, source))[1]

    def update(self, item_id: int, text: str) -> bool:
        return self._run("UPDATE memory SET text=? WHERE id=?", (text, item_id))[2] == 1

    def delete(self, item_id: int) -> bool:
        return self._run("DELETE FROM memory WHERE id=?", (item_id,))[2] == 1

    def get(self, item_id: int):
        rows = self._run("SELECT * FROM memory WHERE id=?", (item_id,))[0]
        return rows[0] if rows else None

    def list(self):
        return self._run("SELECT * FROM memory ORDER BY id")[0]


ROUTINE_SCHEMA = """
CREATE TABLE IF NOT EXISTS routines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    time_of_day TEXT NOT NULL,
    task_text TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_run_date TEXT,
    created_at TEXT NOT NULL
)
"""


class RoutineRows:
    """The routines table in the same database. Rows only: the rules are in routines.py."""

    def __init__(self, workspace_dir: Path):
        workspace = Path(workspace_dir)
        workspace.mkdir(parents=True, exist_ok=True)
        self.path = workspace / "tasks.db"
        self._run(ROUTINE_SCHEMA)

    def _run(self, sql: str, values=()):
        """Run one statement and return (rows, new row id, rows changed)."""
        with closing(sqlite3.connect(self.path, timeout=30)) as c:
            c.row_factory = sqlite3.Row
            with c:
                cur = c.execute(sql, values)
                return cur.fetchall(), cur.lastrowid, cur.rowcount

    def insert(self, name: str, time_of_day: str, task_text: str, created_at: str,
               last_run_date: str, limit: int) -> int | None:
        """Add a row unless `limit` rows exist already (checked in the same statement)."""
        _, row_id, changed = self._run(
            "INSERT INTO routines (name, time_of_day, task_text, enabled, last_run_date, "
            "created_at) SELECT ?, ?, ?, 1, ?, ? WHERE (SELECT COUNT(*) FROM routines) < ?",
            (name, time_of_day, task_text, last_run_date, created_at, limit))
        return row_id if changed == 1 else None

    def get(self, routine_id: int):
        rows = self._run("SELECT * FROM routines WHERE id=?", (routine_id,))[0]
        return rows[0] if rows else None

    def list(self):
        return self._run("SELECT * FROM routines ORDER BY id")[0]

    def set_enabled(self, routine_id: int, enabled: bool, last_run_date: str | None) -> bool:
        if enabled:
            sql, values = ("UPDATE routines SET enabled=1, last_run_date=? WHERE id=?",
                           (last_run_date, routine_id))
        else:
            sql, values = "UPDATE routines SET enabled=0 WHERE id=?", (routine_id,)
        return self._run(sql, values)[2] == 1

    def delete(self, routine_id: int) -> bool:
        return self._run("DELETE FROM routines WHERE id=?", (routine_id,))[2] == 1

    def claim_day(self, routine_id: int, day: str) -> bool:
        """Mark `day` as handled. True for exactly one caller: a day is never handled twice."""
        return self._run(
            "UPDATE routines SET last_run_date=? WHERE id=? AND enabled=1 "
            "AND IFNULL(last_run_date, '') < ?", (day, routine_id, day))[2] == 1
