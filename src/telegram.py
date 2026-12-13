"""Telegram chat control: the owner texts the bot, the worker answers.

Long polling only (no webhook, so no public address). The bot token lives in the URL of
every call, so the URL is built in one place and never logged: errors are scrubbed first.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import httpx

from . import personas
from .audit import make_audit
from .config import Config
from .memory import MemoryRefused, MemoryStore, parse_id
from .routines import MAX_ROUTINES, RoutineRefused, RoutineStore
from .tasks import QUEUED, RUNNING, WAITING_APPROVAL, TaskStore

# httpx logs the full request URL (token included) when INFO logging is on.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

API_BASE = "https://api.telegram.org"
POLL_TIMEOUT = 30
MAX_AGE_AT_START = 300      # ignore messages older than this when the worker starts
MAX_COMMANDS_PER_MINUTE = 20
RESULT_LIMIT = 3500
PHOTO_LIMIT = 5 * 1024 * 1024
CARD_LIMIT = 3800           # a message holds 4096 characters
PAIR_WAIT = 600
PAIR_MAX_WRONG = 5          # per account: a 6-digit code must not be guessable by trying
HEALTH_MAX_AGE = 90         # the channel counts as running if a poll succeeded this recently
ANNOUNCE_SECONDS = 2
LOCK_FILE = "telegram.lock"
OWNER_FILE = "telegram_owner.json"
OFFSET_FILE = "telegram_offset.json"
BOT_URL_RE = re.compile(r"bot[0-9]+:[A-Za-z0-9_-]{10,}")
FINAL_EXCLUDED = (QUEUED, RUNNING, WAITING_APPROVAL)

HELP = ("/task <text> - run a browser task (a plain message does the same)\n"
        "/task as <name>: <text> - same, with a persona for this task only\n"
        "/status <id> - status and last result line\n"
        "/tasks - the last 10 tasks\n"
        "/stop <id> - stop a task at its next step\n"
        "/remember <text> - save something for later tasks\n"
        "/memory - list what is saved\n"
        "/memory edit <number> <text> - replace one item\n"
        "/forget <number> - delete one item (asks first)\n"
        "/memory clear - delete everything (asks first)\n"
        "/routine add <name> <HH:MM> <text> - run a task every day at that time\n"
        "/routine list | on <id> | off <id> | delete <id>\n"
        "/help - this list")


class TelegramError(RuntimeError):
    """Safe to log: the token has been removed from the message."""


class TelegramLocked(RuntimeError):
    """Another process already polls this bot."""


def acquire_poll_lock(cfg: Config):
    """Take the one lock that allows polling Telegram; keep the returned file open.

    Two processes polling one bot take updates from each other (HTTP 409), and a button
    press can end up with the process that never sent the card. The lock goes when the
    process does.
    """
    path = Path(cfg.state_dir) / LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.seek(0)
        holder = handle.read().strip() or "unknown"
        handle.close()
        raise TelegramLocked(
            f"another worker already polls Telegram (lock {path}, pid {holder}); "
            "stop it first") from None
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def scrub(text: str, token: str = "") -> str:
    if token:
        text = text.replace(token, "****")
    return BOT_URL_RE.sub("bot****", text)


def say(message: str, token: str = "") -> None:
    print(f"telegram: {scrub(message, token)}", file=sys.stderr, flush=True)


# --- state files --------------------------------------------------------------
def owner_path(cfg: Config) -> Path:
    return Path(cfg.state_dir) / OWNER_FILE


def heartbeat_path(cfg: Config) -> Path:
    return Path(cfg.workspace_dir) / "telegram.heartbeat"


def channel_is_running(cfg: Config) -> bool:
    try:
        return time.time() - heartbeat_path(cfg).stat().st_mtime < HEALTH_MAX_AGE
    except OSError:
        return False


def load_owner(cfg: Config) -> int | None:
    try:
        return int(json.loads(owner_path(cfg).read_text())["chat_id"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_private(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(temp, path)


def save_owner(cfg: Config, chat_id: int) -> None:
    _write_private(owner_path(cfg), {"chat_id": chat_id})  # only the chat id


def load_offset(cfg: Config) -> int | None:
    try:
        return int(json.loads((Path(cfg.state_dir) / OFFSET_FILE).read_text())["offset"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_offset(cfg: Config, offset: int) -> None:
    _write_private(Path(cfg.state_dir) / OFFSET_FILE, {"offset": offset})


# --- the Bot API ----------------------------------------------------------------
class TelegramAPI:
    def __init__(self, token: str, client: httpx.Client | None = None):
        self._token = token
        self._client = client or httpx.Client(timeout=httpx.Timeout(15, read=POLL_TIMEOUT + 15))

    def __repr__(self) -> str:
        return "TelegramAPI(token='****')"

    def _call(self, method: str, *, json_body=None, data=None, files=None):
        url = f"{API_BASE}/bot{self._token}/{method}"  # contains the token: never logged
        try:
            response = self._client.post(url, json=json_body, data=data, files=files)
            body = response.json()
        except (httpx.HTTPError, ValueError) as e:
            raise TelegramError(scrub(f"{method} failed: {type(e).__name__}: {e}",
                                      self._token)) from None
        if not isinstance(body, dict) or not body.get("ok"):
            description = body.get("description", "") if isinstance(body, dict) else ""
            raise TelegramError(scrub(
                f"{method} refused (HTTP {response.status_code}): {description}", self._token))
        return body["result"]

    def get_updates(self, offset: int | None, timeout: int = POLL_TIMEOUT) -> list[dict]:
        body = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            body["offset"] = offset
        return self._call("getUpdates", json_body=body)

    def send_message(self, chat_id: int, text: str, buttons=None) -> int:
        body = {"chat_id": chat_id, "text": text}
        if buttons:
            body["reply_markup"] = {"inline_keyboard": [buttons]}
        return self._call("sendMessage", json_body=body)["message_id"]

    def send_photo(self, chat_id: int, path: Path, caption: str = "") -> None:
        with open(path, "rb") as f:
            self._call("sendPhoto", data={"chat_id": str(chat_id), "caption": caption},
                       files={"photo": (Path(path).name, f, "image/png")})

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self._call("answerCallbackQuery", json_body={"callback_query_id": callback_id,
                                                      "text": text})


# --- pairing --------------------------------------------------------------------
def new_pairing_code() -> str:
    return f"{secrets.randbelow(10**6):06d}"


def pair(cfg: Config, api, code: str, wait: float = PAIR_WAIT, poll: int = 10,
         clock=time.time) -> int | None:
    """Wait for "/pair <code>" from a private chat; save and return its chat id."""
    started = clock()
    wrong: dict[int, int] = {}
    offset = load_offset(cfg)
    while clock() - started < wait:
        for update in api.get_updates(offset, timeout=poll):
            offset = update["update_id"] + 1
            save_offset(cfg, offset)
            message = update.get("message") or {}
            chat, sender = message.get("chat") or {}, message.get("from") or {}
            if chat.get("type") != "private" or chat.get("id") != sender.get("id"):
                continue
            if message.get("date", 0) < started - 5:
                continue  # sent before pairing began
            parts = (message.get("text") or "").split()
            if len(parts) != 2 or parts[0].split("@")[0] != "/pair":
                continue
            if wrong.get(sender["id"], 0) >= PAIR_MAX_WRONG:
                continue
            if not secrets.compare_digest(parts[1].encode(), code.encode()):
                wrong[sender["id"]] = wrong.get(sender["id"], 0) + 1
                continue  # wrong codes get no reply
            save_owner(cfg, chat["id"])
            api.send_message(chat["id"], "Paired. This chat now controls the agent. Try /help.")
            return chat["id"]
    return None


# --- the bot --------------------------------------------------------------------
class Bot:
    def __init__(self, cfg: Config, store: TaskStore, api, owner: int, started: float | None = None,
                 clock=time.time):
        self.cfg, self.store, self.api, self.owner, self.clock = cfg, store, api, owner, clock
        self.cutoff = (clock() if started is None else started) - MAX_AGE_AT_START
        self._commands: deque[float] = deque()
        # (task, approval) -> one-time tokens for the card and for its confirmation message
        self._pending: dict[tuple[int, int], dict] = {}
        self._cards: dict[tuple[int, int], int] = {}   # (task, approval) -> card message id
        self.memory = MemoryStore(cfg)
        self.routines = RoutineStore(cfg)
        self._deletions: dict[str, tuple] = {}  # one-time token -> (item numbers, all?, expires)

    # -- incoming ----------------------------------------------------------------
    def handle_update(self, update: dict) -> None:
        if "message" in update:
            self._on_message(update["message"])
        elif "callback_query" in update:
            self._on_callback(update["callback_query"], update.get("update_id"))

    def _is_owner(self, chat: dict, sender: dict) -> bool:
        return (chat.get("type") == "private" and chat.get("id") == self.owner
                and sender.get("id") == self.owner)

    def _on_message(self, message: dict) -> None:
        if not self._is_owner(message.get("chat") or {}, message.get("from") or {}):
            return  # silently: no reply, nothing logged
        if message.get("date", 0) < self.cutoff:
            return  # backlog from before the worker started
        text = (message.get("text") or "").strip()
        if not text:
            return
        now = self.clock()
        while self._commands and now - self._commands[0] > 60:
            self._commands.popleft()
        if len(self._commands) >= MAX_COMMANDS_PER_MINUTE:
            self.reply("Slow down: at most 20 commands a minute.")
            return
        self._commands.append(now)
        command, argument = (text.split(maxsplit=1) + [""])[:2]
        argument = argument.strip()
        if not command.startswith("/"):
            self._submit(text)
            return
        command = command.split("@")[0].lower()
        if command == "/task":
            self._submit_task(argument)
        elif command == "/status":
            self._status(argument)
        elif command == "/tasks":
            self._tasks()
        elif command == "/stop":
            self._stop(argument)
        elif command == "/remember":
            self._remember(argument)
        elif command == "/memory":
            self._memory(argument)
        elif command == "/forget":
            self._forget(argument)
        elif command == "/routine":
            self._routine(argument)
        elif command in ("/help", "/start"):
            self.reply(HELP)
        else:
            self.reply("Unknown command. Try /help.")

    def reply(self, text: str, **kw):
        return self.api.send_message(self.owner, text, **kw)

    def _task_id(self, argument: str) -> int | None:
        argument = argument.lstrip("#")
        return int(argument) if argument.isascii() and argument.isdigit() else None

    def _submit_task(self, argument: str) -> None:
        parsed = personas.parse_task_as(argument)
        if parsed is None:
            self._submit(argument)
            return
        name, prompt = parsed
        try:
            personas.load(name)  # known name and a usable file, or nothing is queued
        except Exception:  # PersonaError or anything unexpected: nothing is queued
            self.reply(personas.unknown_reply() if name not in personas.NAMES
                       else personas.unavailable_reply(name))
            return
        self._submit(prompt, persona=name)

    def _submit(self, prompt: str, persona: str = "") -> None:
        if not prompt:
            self.reply("Usage: /task as <name>: <what to do>" if persona
                       else "Usage: /task <what to do>")
        elif len(prompt) > 4000:
            self.reply("That is too long (4000 characters at most).")
        else:
            task_id = self.store.create(prompt, status=QUEUED, target="browser",
                                        connectors=(), origin="telegram", persona=persona)
            self.reply(f"Task {task_id} queued. I will send the result here.")

    def _status(self, argument: str) -> None:
        task_id = self._task_id(argument)
        task = self.store.get(task_id) if task_id else None
        if task is None:
            self.reply("Usage: /status <id> (no task with that id)")
            return
        last = (task["result"] or "").strip().splitlines()
        line = f"\n{self.cfg.redact(last[-1])[:300]}" if last else ""
        self.reply(f"Task {task['id']}: {task['status']}{line}")

    def _tasks(self) -> None:
        rows = self.store.list()[:10]
        if not rows:
            self.reply("No tasks yet.")
            return
        self.reply("\n".join(
            f"{r['id']} {r['status']}: {self.cfg.redact(r['prompt'])[:60]}" for r in rows))

    def _stop(self, argument: str) -> None:
        task_id = self._task_id(argument)
        if task_id is None:
            self.reply("Usage: /stop <id>")
        elif self.store.request_stop(task_id):
            self.reply(f"Task {task_id} will stop at its next step.")
        else:
            self.reply(f"Task {task_id} is not running.")

    # -- routines ----------------------------------------------------------------------
    def _routine(self, argument: str) -> None:
        verb, rest = (argument.split(maxsplit=1) + ["", ""])[:2]
        verb = verb.lower()
        now = datetime.fromtimestamp(self.clock(), timezone.utc)
        if verb == "add":
            name, at, text = (rest.split(maxsplit=2) + ["", "", ""])[:3]
            if not name or not at:
                self.reply("Usage: /routine add <name> <HH:MM> <task text>")
                return
            try:
                routine_id = self.routines.add(name, at, text, now)
            except RoutineRefused as e:  # the message never repeats the text
                self.reply(str(e))
                return
            self.reply(f"Routine {routine_id} saved: every day at {at} ({self.cfg.timezone}). "
                       "Each run is an ordinary task, so approvals work as usual.")
        elif verb == "list" and not rest:
            rows = self.routines.list()
            if not rows:
                self.reply("No routines. Add one with /routine add <name> <HH:MM> <task text>.")
                return
            self.reply("\n".join(
                f"{r['id']} {'on' if r['enabled'] else 'off'} {r['time_of_day']} {r['name']}: "
                f"{self.cfg.redact(r['task_text'])[:40]}" for r in rows)
                + f"\nTimes are {self.cfg.timezone}. Limit {MAX_ROUTINES}.")
        elif verb in ("on", "off", "delete"):
            routine_id = parse_id(rest)
            if routine_id is None:
                self.reply(f"Usage: /routine {verb} <id> (see /routine list)")
            elif verb == "delete":
                self.reply(f"Routine {routine_id} deleted." if self.routines.delete(routine_id)
                           else f"There is no routine {routine_id}.")
            elif self.routines.set_enabled(routine_id, verb == "on", now):
                self.reply(f"Routine {routine_id} is {verb}.")
            else:
                self.reply(f"There is no routine {routine_id}.")
        else:
            self.reply("Usage: /routine add <name> <HH:MM> <text>, /routine list, "
                       "/routine on|off|delete <id>")

    # -- memory ------------------------------------------------------------------------
    def _remember(self, text: str) -> None:
        if not text:
            self.reply("Usage: /remember <text>")
            return
        try:
            self.reply(f"Saved as item {self.memory.add(text, 'telegram')}.")
        except MemoryRefused as e:
            self.reply(f"{e} You may want to delete your message from this chat.")

    def _memory(self, argument: str) -> None:
        if not argument:
            self._list_memory()
            return
        verb, rest = (argument.split(maxsplit=1) + [""])[:2]
        if verb.lower() == "clear" and not rest:
            ids = tuple(r["id"] for r in self.memory.list())
            if not ids:
                self.reply("Nothing is saved.")
            else:
                self._ask_to_delete(f"Delete all {len(ids)} memory item(s)?", ids, "Delete all")
        elif verb.lower() == "edit":
            number, text = (rest.split(maxsplit=1) + ["", ""])[:2]
            item_id = parse_id(number)
            if item_id is None or not text:
                self.reply("Usage: /memory edit <number> <text>")
                return
            try:
                done = self.memory.edit(item_id, text)
            except MemoryRefused as e:
                self.reply(f"{e} You may want to delete your message from this chat.")
                return
            self.reply(f"Item {item_id} updated." if done else f"There is no item {item_id}.")
        else:
            self.reply("Usage: /memory, /memory edit <number> <text> or /memory clear")

    def _list_memory(self) -> None:
        items = self.memory.list()
        if not items:
            self.reply("Nothing is saved. Add with /remember <text>.")
            return
        page = ""
        for r in items:
            line = f"{r['id']}. {self.cfg.redact(r['text'])}"
            if page and len(page) + len(line) + 1 > CARD_LIMIT:
                self.reply(page)
                page = ""
            page = f"{page}\n{line}" if page else line
        self.reply(page)

    def _forget(self, argument: str) -> None:
        item_id = parse_id(argument)
        if item_id is None:
            self.reply("Usage: /forget <number> (see /memory)")
        elif self.memory.get(item_id) is None:
            self.reply(f"There is no item {item_id}.")
        else:  # the card names the number only, never the text
            self._ask_to_delete(f"Forget memory item {item_id}?", (item_id,), "Forget")

    def _ask_to_delete(self, question: str, ids: tuple, yes: str) -> None:
        token = secrets.token_hex(8)
        self._deletions[token] = (ids, self.clock() + self.cfg.approval_timeout)
        minutes = max(1, round(self.cfg.approval_timeout / 60))
        self.reply(f"{question}\n\nOnly {yes} deletes; Cancel, or no answer within {minutes} "
                   "min, keeps everything.",
                   buttons=[{"text": "Cancel", "callback_data": f"mem:n:{token}"},
                            {"text": yes, "callback_data": f"mem:y:{token}"}])

    def _on_memory_button(self, query: dict, verb: str, token: str) -> None:
        pending = self._deletions.pop(token, None) if verb in ("y", "n") else None
        if pending is None or self.clock() > pending[1]:
            self.api.answer_callback(query["id"], "No longer valid.")
        elif verb == "n":
            self.api.answer_callback(query["id"], "Cancelled")
            self.reply("Cancelled; nothing was deleted.")
        else:
            count = self.memory.clear(pending[0])  # only what existed when the card was sent
            self.api.answer_callback(query["id"], "Deleted")
            self.reply(f"Deleted {count} memory item(s).")

    # -- approval buttons -----------------------------------------------------------
    def _on_callback(self, query: dict, update_id: int | None = None) -> None:
        message = query.get("message") or {}
        if not self._is_owner(message.get("chat") or {}, query.get("from") or {}):
            return
        if message.get("date", 0) < self.cutoff:
            return
        data = query.get("data", "")
        if data.startswith("mem:"):
            self._on_memory_button(query, *(data.split(":", 2)[1:] + [""])[:2])
            return
        try:
            verb, task, number, token = query.get("data", "").split(":")
            key = (int(task), int(number))
            role = {"d": "card", "a": "card", "c": "confirm", "x": "confirm"}[verb]
        except (ValueError, KeyError):
            return
        state = self._pending.get(key)
        expected = state.get(role) if state else None
        if expected is None or not secrets.compare_digest(token.encode(), expected.encode()):
            self.api.answer_callback(query["id"], "No longer valid.")
            return  # a wrong token does not use up the real one
        if verb == "a" and self._needs_confirmation(key):
            self._ask_to_confirm(key, state, query)  # the first Allow tap decides nothing
            return
        decision = "allow" if verb in ("a", "c") else "deny"
        try:
            audit = make_audit(self.cfg.state_dir, "telegram", query["from"]["id"],
                               update_id=update_id, message_id=message.get("message_id"))
        except OSError as e:
            say(f"cannot record the audit trail, so no decision was taken: {type(e).__name__}")
            self.api.answer_callback(query["id"], "Could not record that; it counts as deny.")
            return
        del self._pending[key]  # one-time: a second press finds nothing
        if self.store.decide(key[0], decision, key[1], audit):
            word = "allowed" if decision == "allow" else "denied"
            self.api.answer_callback(query["id"], word.capitalize())
            self.reply(f"Task {key[0]} {word} at {self._clock_text()}")  # the card stays as sent
        else:
            self.api.answer_callback(query["id"], "Too late: the task is no longer waiting")

    def _clock_text(self) -> str:
        return time.strftime("%H:%M:%S", time.localtime(self.clock()))

    def _needs_confirmation(self, key) -> bool:
        task = self.store.get(key[0])
        return bool(task and task["status"] == WAITING_APPROVAL and task["approval_id"] == key[1]
                    and task["approval_risky"])

    def _ask_to_confirm(self, key, state: dict, query: dict) -> None:
        if state.get("confirm") is not None:
            self.api.answer_callback(query["id"], "Confirm or cancel in the message below.")
            return
        task = self.store.get(key[0])
        token = secrets.token_hex(8)
        state["confirm"] = token
        action = self.cfg.redact(task["approval_action"] or "")[:CARD_LIMIT - 300]
        self.api.answer_callback(query["id"], "Confirm to allow.")
        # Cancel first, as Deny is on the card: the safe answer is the one under the thumb.
        self.reply(f"Confirm allow? Task {key[0]}:\n\n{action}\n\n"
                   "Only Confirm lets it happen; Cancel or no answer counts as deny.",
                   buttons=[{"text": "Cancel", "callback_data": f"x:{key[0]}:{key[1]}:{token}"},
                            {"text": "Confirm", "callback_data": f"c:{key[0]}:{key[1]}:{token}"}])

    # -- outgoing: approval cards and results -----------------------------------------
    def tick(self) -> None:
        """Send what is new: approval cards first, then finished results."""
        for task in self.store.waiting_for_card():
            self._send_card(task)
        self._report_unanswered()
        for task in self.store.finished_to_report():
            self._send_result(task)

    def _report_unanswered(self) -> None:
        """A card nobody answered (time ran out, or the task was stopped) gets a notice."""
        for key in list(self._pending):
            task = self.store.get(key[0])
            if task and task["status"] == WAITING_APPROVAL and task["approval_id"] == key[1]:
                continue
            del self._pending[key]
            if task and task["approval_decision"] is None:
                what = "stopped" if task["stop_requested"] else "denied (no answer in time)"
                self.reply(f"Task {key[0]} {what} at {self._clock_text()}")

    def _send_card(self, task) -> None:
        key = (task["id"], task["approval_id"])
        action = task["approval_action"] or "(no description)"
        minutes = max(1, round((task["approval_expires"] - self.clock()) / 60))
        head = f"Task {task['id']} needs your approval:\n\n"
        tail = f"\n\nAllow or deny within {minutes} min; no answer counts as deny."
        if task["approval_risky"]:
            tail += "\nThis action changes something, so Allow will ask you to confirm."
        token = secrets.token_hex(8)  # shared by the two buttons: the first press wins
        self._pending[key] = {"card": token, "confirm": None}
        buttons = [{"text": "Deny", "callback_data": f"d:{key[0]}:{key[1]}:{token}"}]
        if len(head) + len(action) + len(tail) > CARD_LIMIT:
            # Never ask for approval of something that cannot be shown in full.
            action = action[:CARD_LIMIT - len(head) - 200]
            tail = "\n\n[Too long to show in full, so only Deny is offered.]"
        else:
            buttons.append({"text": "Allow", "callback_data": f"a:{key[0]}:{key[1]}:{token}"})
        self._cards[key] = self.reply(head + self.cfg.redact(action) + tail, buttons=buttons)
        self.store.set_card_sent(task["id"], task["approval_id"])

    def _send_result(self, task) -> None:
        if task["tg_progress"] == "":
            result = self.cfg.redact(task["result"] or "(no result)")
            if len(result) > RESULT_LIMIT:
                result = result[:RESULT_LIMIT] + "\n[truncated]"
            self.reply(f"Task {task['id']} {task['status']}:\n\n{result}")
            self.store.set_report(task["id"], "text", task["tg_shot"])
        shot = self._newest_screenshot(task["id"])
        if shot is not None and shot.name != task["tg_shot"]:
            try:
                self.api.send_photo(self.owner, shot, f"Task {task['id']}")
                self.store.set_report(task["id"], "done", shot.name)
                return
            except (TelegramError, OSError) as e:
                say(f"could not send a screenshot: {e}", self.cfg.telegram_token)
        self.store.set_report(task["id"], "done", task["tg_shot"])

    def _newest_screenshot(self, task_id: int) -> Path | None:
        folder = Path(self.cfg.workspace_dir) / "tasks" / str(task_id)
        names = sorted(p for p in folder.glob("step-[0-9][0-9][0-9].png") if p.is_file())
        if not names or names[-1].stat().st_size >= PHOTO_LIMIT:
            return None
        return names[-1]


# --- running inside the worker --------------------------------------------------------
class Channel:
    """Two threads: one polls for messages, one announces approvals and results."""

    def __init__(self, cfg: Config, store: TaskStore, api, stop: threading.Event,
                 announce_seconds: float = ANNOUNCE_SECONDS, backoff=(5, 60),
                 pair_check_seconds: float = 5):
        self.cfg, self.store, self.api, self.stop = cfg, store, api, stop
        self.announce_seconds, self.backoff = announce_seconds, backoff
        self.pair_check_seconds = pair_check_seconds
        self.bot: Bot | None = None
        self.lock = None
        self.threads = [threading.Thread(target=self._poll, name="telegram-poll", daemon=True),
                        threading.Thread(target=self._announce, name="telegram-announce",
                                         daemon=True)]

    def start(self) -> None:
        for thread in self.threads:
            thread.start()

    def _say(self, message: str) -> None:
        say(message, self.cfg.telegram_token)

    def _bot(self) -> Bot | None:
        owner = load_owner(self.cfg)
        if owner is None:
            self.bot = None
            return None
        if self.bot is None or self.bot.owner != owner:
            self.bot = Bot(self.cfg, self.store, self.api, owner)
            self._say("owner paired; listening for commands")
        return self.bot

    def _poll(self) -> None:
        delay, announced_unpaired, last_error = self.backoff[0], False, ""
        offset = load_offset(self.cfg)
        while not self.stop.is_set():
            bot = self._bot()
            if bot is None:
                if not announced_unpaired:
                    self._say("not paired yet; run `python -m src.cli telegram-pair`")
                    announced_unpaired = True
                self.stop.wait(self.pair_check_seconds)
                continue
            announced_unpaired = False
            try:
                updates = self.api.get_updates(offset)
                heartbeat_path(self.cfg).touch()
                delay, last_error = self.backoff[0], ""
            except TelegramError as e:
                if str(e) != last_error:  # one line per distinct problem
                    self._say(f"cannot poll: {e}")
                    last_error = str(e)
                self.stop.wait(delay)
                delay = min(delay * 2, self.backoff[1])
                continue
            for update in updates:
                offset = update["update_id"] + 1
                save_offset(self.cfg, offset)  # before handling: a command runs at most once
                try:
                    bot.handle_update(update)
                except Exception as e:  # one bad update must not end the channel
                    self._say(f"update failed: {type(e).__name__}")
        heartbeat_path(self.cfg).unlink(missing_ok=True)

    def _announce(self) -> None:
        while not self.stop.wait(self.announce_seconds):
            bot = self.bot
            if bot is None:
                continue
            try:
                bot.tick()
            except TelegramError as e:
                self._say(f"cannot send: {e}")
            except Exception as e:
                self._say(f"announce failed: {type(e).__name__}")


def start_channel(cfg: Config, store: TaskStore, stop: threading.Event, api=None):
    """Start the channel if a bot token is configured; otherwise say so and stay off."""
    if not cfg.telegram_token:
        say("off: TELEGRAM_BOT_TOKEN is not set in .env")
        if cfg.approval_mode == "telegram":
            say("APPROVAL_MODE=telegram but the channel is off: approvals will be denied")
        return None
    lock = acquire_poll_lock(cfg)  # raises TelegramLocked: a second poller must not start
    channel = Channel(cfg, store, api or TelegramAPI(cfg.telegram_token), stop)
    channel.lock = lock  # held until the process ends
    channel.start()
    say("on: long polling (a message is only handled once a chat is paired)")
    return channel
