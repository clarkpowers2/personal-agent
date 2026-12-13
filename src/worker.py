"""Background worker: runs queued tasks one at a time through the existing agent loop.

Nobody is at a terminal. By default (APPROVAL_MODE=auto_deny) every approval is denied
and the task stops; with APPROVAL_MODE=console the worker waits for an answer through the
console API or Telegram. Stop requests (Ctrl+C / SIGTERM, or the owner's) take effect between steps.
All of this is done by wrapping the client and tool handed to run_agent; the loop itself
is unchanged.
"""
from __future__ import annotations

import asyncio
import json
import signal
import sys
import threading
import time
from contextlib import contextmanager

from .approvals import Approvals
from .browser import Browser
from .computer_tool import ComputerTool, DesktopClient, DesktopComputerTool
from .config import Config, mask_key
from .connectors.registry import ConnectorError
from . import telegram
from .console_approvals import ApprovalWaiter, needs_navigation_check
from .desktop import Desktop
from .extensions import Extensions
from .loop import RunResult, _append_log, run_agent
from . import personas, routines
from .memory import recall
from .tasks import DESKTOP_DISABLED, DONE, FAILED, NEEDS_APPROVAL, REFUSED, TaskStore

IDLE_SECONDS = 5
STOPPED_BY_OWNER = "stopped by owner"


class StopTask(Exception):
    """Raised from the client/tool wrappers to end the current task."""


class StopFlag:
    def __init__(self):
        self.requested = False

    def set(self, *_signal_args) -> None:
        self.requested = True


class DenyApprovals(Approvals):
    """Never asks: records what needed approval and denies it."""

    def __init__(self, allowed_domains=(), desktop_apps=()):
        super().__init__(allowed_domains, desktop_apps=desktop_apps)
        self.denied: list[str] = []
        self.aborted = False  # a stop arrived while an action needed approval

    def confirm(self, reason: str, risky: bool = False) -> bool:
        self.denied.append(self.hide(reason))
        return False

    def before_tool(self, name: str, inp: dict) -> None:
        pass

    @property
    def blocked(self) -> bool:
        return bool(self.denied) or self.aborted

    def summary(self) -> str:
        return "Denied automatically (no approval in worker mode): " + " | ".join(self.denied)


class ConsoleApprovals(DenyApprovals):
    """Waits for the owner's answer through the console. Anything but "allow" denies."""

    def __init__(self, waiter: ApprovalWaiter, allowed_domains=(), desktop_apps=()):
        super().__init__(allowed_domains, desktop_apps=desktop_apps)
        self.waiter = waiter
        self.page_url = lambda: ""  # set once the browser exists

    def confirm(self, reason: str, risky: bool = False) -> bool:
        if self.blocked:  # the task is ending: do not ask again
            return False
        url = self.page_url()
        if url and url != "about:blank":
            reason = f"{reason} (current page: {self.hide(url)[:200]})"
        reason = self.hide(self.waiter.cfg.redact(reason))
        answer = self.waiter.ask(reason, risky)
        if answer == "allow":
            return True
        if answer == "stopped":
            self.aborted = True
            return False
        why = {
            "deny": "Denied by owner",
            "timeout": f"No decision within {self.waiter.cfg.approval_timeout:g} seconds, denied",
            "unavailable": f"{self.waiter.channel} not running, denied automatically",
            "unaudited": "Decision had no audit record, denied",
        }[answer]
        self.denied.append(f"{why}: {reason}")
        return False

    def before_tool(self, name: str, inp: dict) -> None:
        # Ask about a new domain before loading starts: waiting inside the page load
        # would run into the browser's 30 second navigation timeout.
        if needs_navigation_check(name, inp):
            self.check_navigation(inp["url"])

    def summary(self) -> str:
        return " | ".join(self.denied)


class _GuardedClient:
    """The loop calls messages.create once at the start of every step."""

    def __init__(self, client, approvals: DenyApprovals, stopping):
        self._client, self._approvals, self._stopping = client, approvals, stopping
        self.messages = self

    def create(self, **kwargs):
        if self._approvals.blocked or self._stopping():
            raise StopTask
        return self._client.messages.create(**kwargs)


class _GuardedTool:
    """Ends the task as soon as a tool call has run into an approval."""

    def __init__(self, tool, approvals: DenyApprovals):
        self._tool, self._approvals = tool, approvals

    def execute(self, name, inp):
        self._approvals.before_tool(name, inp)
        if self._approvals.blocked:
            raise StopTask
        out = self._tool.execute(name, inp)
        if self._approvals.blocked:
            raise StopTask
        return out


@contextmanager
def _own_session_subprocesses():
    """Start Playwright's driver in its own session.

    Otherwise Ctrl+C (sent to the whole process group) reaches the driver, which closes
    the browser in the middle of the step we want to finish.
    """
    original = asyncio.create_subprocess_exec

    async def spawn(*args, **kwargs):
        kwargs["start_new_session"] = True
        return await original(*args, **kwargs)

    asyncio.create_subprocess_exec = spawn
    try:
        yield
    finally:
        asyncio.create_subprocess_exec = original


def _launch_browser(cfg: Config, approvals: Approvals) -> Browser:
    with _own_session_subprocesses():
        return Browser(cfg.chromium_path, nav_guard=approvals.check_navigation)


def _open_desktop(cfg: Config, approvals: Approvals) -> Desktop:
    return Desktop(cfg)


def run_queued_task(task, cfg: Config, client, store: TaskStore, stop: StopFlag,
                    browser_factory=_launch_browser, desktop_factory=_open_desktop) -> str:
    """Run one claimed task, save its final status and result, and return the status."""
    task_id = task["id"]
    log_path = cfg.log_dir / f"{task_id}.jsonl"
    if task["target"] == "desktop" and not cfg.desktop_enabled:
        return _fail_before_start(task_id, cfg, store, log_path, DESKTOP_DISABLED)
    persona = None
    if task["persona"]:  # before any approval waiter exists; the name only is logged
        try:
            persona = personas.load(task["persona"])
        except Exception:  # PersonaError or anything unexpected: the persona is unavailable
            return _fail_before_start(task_id, cfg, store, log_path, "persona unavailable")
        _append_log(log_path, cfg, {"event": "persona", "name": persona.name,
                                    "note": "stub persona" if persona.stub else "loaded"})

    def owner_stop() -> bool:
        return store.stop_requested(task_id)

    def stopping() -> bool:
        return stop.requested or owner_stop()

    waiter = None
    if cfg.approval_mode in ("console", "telegram"):
        if cfg.approval_mode == "telegram":
            waiter = ApprovalWaiter(cfg, store, task_id, stopping, channel="Telegram",
                                    available=lambda: telegram.channel_is_running(cfg))
        else:
            waiter = ApprovalWaiter(cfg, store, task_id, stopping)
        approvals = ConsoleApprovals(waiter, cfg.allowed_domains, cfg.desktop_apps)
    else:
        approvals = DenyApprovals(cfg.allowed_domains, cfg.desktop_apps)
    memory = recall(cfg)
    cfg = memory.cfg
    approvals.hide = cfg.hide_memory
    _append_log(log_path, cfg, {"event": "memory_recall", "count": memory.count})
    try:  # a missing or broken connector ends the task before any model call
        extensions = Extensions.open(cfg, approvals, json.loads(task["connectors"]))
    except ConnectorError as e:
        return _fail_before_start(task_id, cfg, store, log_path, str(e))
    cfg = extensions.cfg
    if waiter is not None:
        waiter.cfg = cfg  # also masks this task's connector credentials
    backend = result = error = None
    try:
        if persona is not None:
            client = persona.wrap_client(client)
        client = extensions.wrap_client(memory.wrap_client(client))
        if task["target"] == "desktop":
            backend = desktop_factory(cfg, approvals)
            tool = DesktopComputerTool(backend, approvals)
            task_client = DesktopClient(client, cfg.desktop_apps)
        elif task["target"] == "browser":
            backend = browser_factory(cfg, approvals)
            if waiter is not None:
                approvals.page_url = lambda: getattr(backend, "url", "")
            tool = ComputerTool(backend, approvals)
            task_client = client
        else:
            raise ValueError(f"unknown target {task['target']!r}")
        result = run_agent(
            client=_GuardedClient(task_client, approvals, stopping), cfg=cfg, browser=backend,
            tool=_GuardedTool(extensions.wrap_tool(tool), approvals),
            prompt=task["prompt"], step_dir=store.task_dir(task_id), log_path=log_path,
        )
    except StopTask:
        pass
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
    finally:
        try:
            if backend is not None:
                backend.close()
        finally:
            extensions.close()

    status, text = _outcome(approvals, stop, result, error, owner_stop())
    text = cfg.redact(text)
    _append_log(log_path, cfg, {"event": "worker_finish", "status": status, "result": text})
    store.finish(task_id, status, text)
    return status


def _fail_before_start(task_id: int, cfg: Config, store: TaskStore, log_path, reason: str) -> str:
    # `reason` is a fixed text or a ConnectorError, which never holds a credential.
    _append_log(log_path, cfg, {"event": "worker_finish", "status": FAILED, "result": reason})
    store.finish(task_id, FAILED, reason)
    return FAILED


def _outcome(approvals: DenyApprovals, stop: StopFlag, result: RunResult | None,
             error: str | None, owner_stopped: bool = False) -> tuple[str, str]:
    if approvals.denied:
        return NEEDS_APPROVAL, approvals.summary()
    if result is None:
        if error is None and owner_stopped:
            return FAILED, STOPPED_BY_OWNER
        if error is None and stop.requested:
            return FAILED, "interrupted"
        return FAILED, error or "stopped without a result"
    if result.status in (DONE, REFUSED):
        return result.status, result.text
    return FAILED, f"{result.status}: {result.text}"


def _check_routines(cfg: Config, store: TaskStore) -> None:
    """Start due routines as ordinary queued tasks. A failure here never stops the worker."""
    try:
        for event in routines.run_due(cfg, store):
            _say(event.message())
    except Exception as e:
        _say(f"routine check failed: {type(e).__name__}")


def work(cfg: Config, client, store: TaskStore, stop: StopFlag,
         browser_factory=_launch_browser, desktop_factory=_open_desktop) -> None:
    """Claim and run queued tasks until a stop is requested."""
    while not stop.requested:
        _check_routines(cfg, store)
        task = store.claim_next_task()
        if task is None:
            deadline = time.monotonic() + IDLE_SECONDS
            while not stop.requested and time.monotonic() < deadline:
                time.sleep(0.2)
            continue
        _say(f"task {task['id']} started")
        status = run_queued_task(task, cfg, client, store, stop, browser_factory, desktop_factory)
        _say(f"task {task['id']} finished: {status}")


def run_worker(cfg: Config) -> int:
    import anthropic

    stop = StopFlag()
    signal.signal(signal.SIGINT, stop.set)
    signal.signal(signal.SIGTERM, stop.set)
    _say(f"worker started: model={cfg.model} api_key={mask_key(cfg.api_key)} "
         f"max_steps={cfg.max_steps}")
    store = TaskStore(cfg.workspace_dir)
    channel_stop = threading.Event()  # set when the worker is done, which ends the chat threads
    try:
        telegram.start_channel(cfg, TaskStore(cfg.workspace_dir), channel_stop)
    except telegram.TelegramLocked as e:
        _say(f"telegram: {e}; exiting")
        return 3  # also keeps this worker from running tasks the first one already runs
    try:
        work(cfg, anthropic.Anthropic(api_key=cfg.api_key), store, stop)
    finally:
        channel_stop.set()
    _say("worker stopped")
    return 0


def _say(message: str) -> None:
    print(message, file=sys.stderr, flush=True)
