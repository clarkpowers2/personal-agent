"""Routines: a saved task that runs once a day at a set time.

A routine only ever creates an ordinary queued task (origin "routine", no persona, no
connectors, the default target). That task then takes the normal path, so every approval
rule applies to it exactly as to a task typed in the chat. Nothing here touches approval
settings, allowlists or connectors.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import Config
from .tasks import QUEUED, RoutineRows, TaskStore

MAX_ROUTINES = 10
MAX_TASK_CHARS = 4000
GRACE_SECONDS = 15 * 60   # later than this after the set time counts as a missed run
LOG_FILE = "routines.jsonl"
TIME_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,30}")
SKIPPED = "routine skipped: worker was not running"


class RoutineRefused(ValueError):
    """Safe to show: the message never repeats the task text."""


def zone(cfg: Config) -> ZoneInfo:
    return ZoneInfo(cfg.timezone)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _seconds(time_of_day: str) -> int:
    hours, minutes = time_of_day.split(":")
    return int(hours) * 3600 + int(minutes) * 60


def _today_and_yesterday(cfg: Config, now: datetime) -> tuple[str, str, int]:
    local = now.astimezone(zone(cfg))
    seconds = local.hour * 3600 + local.minute * 60 + local.second
    return (local.date().isoformat(), (local.date() - timedelta(days=1)).isoformat(), seconds)


class RoutineStore:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.rows = RoutineRows(cfg.workspace_dir)

    def _log(self, event: str, routine_id: int, task_id: int | None = None) -> None:
        """Ids only: no name and no task text is ever written."""
        record = {"ts": _utc_now().isoformat(timespec="seconds"), "event": event,
                  "routine": int(routine_id)}
        if task_id is not None:
            record["task"] = int(task_id)
        path = Path(self.cfg.log_dir) / LOG_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

    def _handled_through(self, time_of_day: str, now: datetime) -> str:
        """The newest day that needs no run: today if its time has passed, else yesterday.
        A routine saved or switched on starts from here, so it never runs for the past."""
        today, yesterday, seconds = _today_and_yesterday(self.cfg, now)
        return today if seconds >= _seconds(time_of_day) else yesterday

    def add(self, name: str, time_of_day: str, task_text: str, now: datetime | None = None) -> int:
        now = now or _utc_now()
        if not NAME_RE.fullmatch(name or ""):
            raise RoutineRefused("The name may use letters, numbers, - and _ only (30 at most).")
        if not TIME_RE.fullmatch(time_of_day or ""):
            raise RoutineRefused("The time must be HH:MM on a 24-hour clock, like 07:30.")
        task_text = (task_text or "").strip()
        if not task_text:
            raise RoutineRefused("The task text is empty.")
        if len(task_text) > MAX_TASK_CHARS:
            raise RoutineRefused(f"The task text is too long ({MAX_TASK_CHARS} characters at most).")
        routine_id = self.rows.insert(
            name, time_of_day, task_text, now.isoformat(timespec="seconds"),
            self._handled_through(time_of_day, now), MAX_ROUTINES)
        if routine_id is None:
            raise RoutineRefused(f"Not saved: {MAX_ROUTINES} routines is the limit. Delete one first.")
        self._log("add", routine_id)
        return routine_id

    def get(self, routine_id: int):
        return self.rows.get(routine_id)

    def list(self):
        return self.rows.list()

    def set_enabled(self, routine_id: int, enabled: bool, now: datetime | None = None) -> bool:
        row = self.rows.get(routine_id)
        if row is None:
            return False
        start = self._handled_through(row["time_of_day"], now or _utc_now())
        done = self.rows.set_enabled(routine_id, enabled, start)
        if done:
            self._log("on" if enabled else "off", routine_id)
        return done

    def delete(self, routine_id: int) -> bool:
        done = self.rows.delete(routine_id)
        if done:
            self._log("delete", routine_id)
        return done


@dataclass(frozen=True)
class Event:
    kind: str          # "fired" | "skipped"
    routine_id: int
    task_id: int | None = None

    def message(self) -> str:
        if self.kind == "fired":
            return f"routine {self.routine_id} started task {self.task_id}"
        return f"{SKIPPED} (routine {self.routine_id})"


def run_due(cfg: Config, store: TaskStore, now: datetime | None = None) -> list[Event]:
    """Start the routines that are due. Called by the worker on every poll.

    A routine fires at most once a day: the day is claimed in the database first, so a
    second check, or a second process, cannot start it again. A run more than GRACE_SECONDS
    late, or a whole day with no check at all, is skipped and logged. Nothing is caught up.
    """
    now = now or _utc_now()
    routines = RoutineStore(cfg)
    today, yesterday, seconds = _today_and_yesterday(cfg, now)
    events: list[Event] = []
    for row in routines.list():
        if not row["enabled"]:
            continue
        routine_id, last = row["id"], row["last_run_date"] or ""
        if last >= today:
            continue
        if last < yesterday:  # an earlier day went by with no run
            if routines.rows.claim_day(routine_id, yesterday):
                routines._log("skipped", routine_id)
                events.append(Event("skipped", routine_id))
        late = seconds - _seconds(row["time_of_day"])
        if late < 0:
            continue  # not yet
        if not routines.rows.claim_day(routine_id, today):
            continue  # someone else handled today
        if late > GRACE_SECONDS:
            routines._log("skipped", routine_id)
            events.append(Event("skipped", routine_id))
            continue
        task_id = store.create(row["task_text"], status=QUEUED, target="browser",
                               connectors=(), origin="routine", persona="")
        routines._log("fired", routine_id, task_id)
        events.append(Event("fired", routine_id, task_id))
    return events
