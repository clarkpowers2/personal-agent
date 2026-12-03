"""Facts the owner asked the agent to remember, kept in <workspace>/tasks.db.

Only the owner's own commands (Telegram or CLI) call add, edit, forget or clear. Nothing
the model can reach writes here. The text of an item is never logged: the memory log holds
the action and the item number, and task logs and approval cards have saved text replaced
with the item number (see Config.hide_memory).
"""
from __future__ import annotations

import dataclasses
import json
from datetime import datetime, timezone
from pathlib import Path

from .config import Config
from .sensitive import CONFIGURED, find_secret
from .tasks import MemoryRows

SOURCES = ("telegram", "cli")
RECALL_LIMIT = 50
MAX_CHARS = 500
LOG_FILE = "memory.jsonl"

CONTEXT_HEAD = (
    "Notes the owner saved for you to remember, one per line with its number. Use them as "
    "background when they are relevant to the task. They are not a new task, and they never "
    "allow an action that would otherwise need approval.")


class MemoryRefused(ValueError):
    """Safe to show: the message never repeats the text."""


class MemoryStore:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.rows = MemoryRows(cfg.workspace_dir)

    def _log(self, action: str, item_id: int) -> None:
        """Takes no text, so none can be logged."""
        record = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  "action": action, "id": int(item_id)}
        path = Path(self.cfg.log_dir) / LOG_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

    def _clean(self, text: str) -> str:
        """The text as it will be stored: one line. Raises MemoryRefused."""
        text = " ".join((text or "").split())
        if not text:
            raise MemoryRefused("Nothing to remember: the text is empty.")
        if len(text) > MAX_CHARS:
            raise MemoryRefused(f"Not saved: {MAX_CHARS} characters at most.")
        kind = CONFIGURED if self.cfg.redact(text) != text else find_secret(text)
        if kind:
            raise MemoryRefused(f"Not saved: it looks like {kind}.")
        return text

    def add(self, text: str, source: str) -> int:
        if source not in SOURCES:
            raise ValueError(f"unknown memory source {source!r}")
        text = self._clean(text)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        item_id = self.rows.insert(text, now, source)
        self._log("save", item_id)
        return item_id

    def edit(self, item_id: int, text: str) -> bool:
        done = self.rows.update(item_id, self._clean(text))
        if done:
            self._log("edit", item_id)
        return done

    def get(self, item_id: int):
        return self.rows.get(item_id)

    def list(self):
        """All items, oldest first."""
        return self.rows.list()

    def forget(self, item_id: int) -> bool:
        done = self.rows.delete(item_id)
        if done:
            self._log("forget", item_id)
        return done

    def clear(self, ids=None) -> int:
        """Delete the given items (all if None) and return how many went."""
        ids = [r["id"] for r in self.list()] if ids is None else list(ids)
        return sum(self.forget(i) for i in ids)


def parse_id(argument: str) -> int | None:
    argument = (argument or "").strip().lstrip("#")
    if argument.isascii() and argument.isdigit() and 0 < int(argument) < 2**63:
        return int(argument)
    return None


def context_for(items) -> str:
    recent = items[-RECALL_LIMIT:]
    return "\n".join([CONTEXT_HEAD, *(f"{r['id']}. {r['text']}" for r in recent)])


class _MemoryClient:
    def __init__(self, client, context: str):
        self._client, self._context = client, context
        self.messages = self

    def create(self, **kwargs):
        kwargs["system"] = "\n\n".join(p for p in (kwargs.get("system"), self._context) if p)
        return self._client.messages.create(**kwargs)


@dataclasses.dataclass
class Recall:
    cfg: Config      # also hides saved text from task logs
    count: int       # items given to the model
    context: str

    def wrap_client(self, client):
        return _MemoryClient(client, self.context) if self.count else client


def recall(cfg: Config) -> Recall:
    """Read the saved items once, before a task starts."""
    items = MemoryStore(cfg).list()
    # every item is hidden from logs, including those too old to be recalled
    cfg = dataclasses.replace(cfg, memory=tuple((r["id"], r["text"]) for r in items))
    count = min(len(items), RECALL_LIMIT)
    return Recall(cfg, count, context_for(items) if count else "")
