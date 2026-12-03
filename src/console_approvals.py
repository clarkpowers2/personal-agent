"""Approvals decided through the console API or Telegram (APPROVAL_MODE=console/telegram).

The worker and the channel that asks the owner meet in the task database. The channel
writes a heartbeat file; without a recent one nobody could answer, so the worker denies at
once, as in auto_deny mode.
"""
from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import urlparse

from .audit import valid_audit
from .config import Config
from .loop import _append_log, _now
from .tasks import TaskStore

HEARTBEAT_SECONDS = 2
HEARTBEAT_MAX_AGE = 10
POLL_SECONDS = 0.5


def heartbeat_path(workspace_dir: Path) -> Path:
    return Path(workspace_dir) / "console.heartbeat"


def console_is_running(workspace_dir: Path) -> bool:
    try:
        age = time.time() - heartbeat_path(workspace_dir).stat().st_mtime
    except OSError:
        return False
    return age < HEARTBEAT_MAX_AGE


class ApprovalWaiter:
    """Asks the owner through the task database and blocks until there is an answer."""

    def __init__(self, cfg: Config, store: TaskStore, task_id: int, stopping, available=None,
                 channel: str = "Console"):
        self.cfg, self.store, self.task_id = cfg, store, task_id
        self.channel = channel  # named in denial texts
        self.available = available or (lambda: console_is_running(cfg.workspace_dir))
        self.stopping = stopping  # () -> bool: owner stop or worker shutdown
        self.log_path = cfg.log_dir / f"{task_id}.jsonl"

    def ask(self, action: str, risky: bool = False) -> str:
        """Returns "allow", "deny", "timeout", "unavailable", "stopped" or "unaudited"."""
        if self.stopping():
            return "stopped"
        if not self.available():
            return "unavailable"
        deadline = time.time() + self.cfg.approval_timeout
        number = self.store.request_approval(self.task_id, action, deadline, risky)
        self._log("approval_requested", action)
        while (time.time() < deadline and not self.stopping()
               and self.store.approval_decision(self.task_id, number) is None):
            time.sleep(POLL_SECONDS)
        # Closing is atomic: a decision that arrives after this is rejected by the API.
        decision = self.store.close_approval(self.task_id, number)
        audit = self.store.approval_audit(self.task_id)
        if self.stopping():
            decision = "stopped"
        elif decision not in ("allow", "deny"):
            decision = "timeout"
        elif not valid_audit(audit):
            decision = "unaudited"  # a decision nobody can account for counts as a denial
        self._log("approval_" + decision, action, audit if decision in ("allow", "deny") else None)
        return decision

    def _log(self, event: str, action: str, audit: dict | None = None) -> None:
        record = {"ts": _now(), "event": event, "action": action}
        if audit is not None:
            record["audit"] = audit
        _append_log(self.log_path, self.cfg, record)


def needs_navigation_check(name: str, inp: dict) -> bool:
    return name == "navigate" and urlparse(str(inp.get("url", ""))).scheme in ("http", "https")
