"""Background worker: runs queued tasks one at a time through the existing agent loop.

Nobody is at a terminal, so every approval is denied and the task stops. Stop requests
(Ctrl+C / SIGTERM) take effect between steps. Both are done by wrapping the client and
tool handed to run_agent; the loop itself is unchanged.
"""
from __future__ import annotations

import asyncio
import signal
import sys
import time
from contextlib import contextmanager

from .approvals import Approvals
from .browser import Browser
from .computer_tool import ComputerTool, DesktopClient, DesktopComputerTool
from .config import Config, mask_key
from .desktop import Desktop
from .loop import RunResult, _append_log, run_agent
from .tasks import DESKTOP_DISABLED, DONE, FAILED, NEEDS_APPROVAL, REFUSED, TaskStore

IDLE_SECONDS = 5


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

    def confirm(self, reason: str) -> bool:
        self.denied.append(reason)
        return False


class _GuardedClient:
    """The loop calls messages.create once at the start of every step."""

    def __init__(self, client, approvals: DenyApprovals, stop: StopFlag):
        self._client, self._approvals, self._stop = client, approvals, stop
        self.messages = self

    def create(self, **kwargs):
        if self._approvals.denied or self._stop.requested:
            raise StopTask
        return self._client.messages.create(**kwargs)


class _GuardedTool:
    """Ends the task as soon as a tool call has run into an approval."""

    def __init__(self, tool, approvals: DenyApprovals):
        self._tool, self._approvals = tool, approvals

    def execute(self, name, inp):
        out = self._tool.execute(name, inp)
        if self._approvals.denied:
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
        _append_log(log_path, cfg,
                    {"event": "worker_finish", "status": FAILED, "result": DESKTOP_DISABLED})
        store.finish(task_id, FAILED, DESKTOP_DISABLED)
        return FAILED
    approvals = DenyApprovals(cfg.allowed_domains, cfg.desktop_apps)
    backend = result = error = None
    try:
        if task["target"] == "desktop":
            backend = desktop_factory(cfg, approvals)
            tool = DesktopComputerTool(backend, approvals)
            task_client = DesktopClient(client, cfg.desktop_apps)
        elif task["target"] == "browser":
            backend = browser_factory(cfg, approvals)
            tool = ComputerTool(backend, approvals)
            task_client = client
        else:
            raise ValueError(f"unknown target {task['target']!r}")
        result = run_agent(
            client=_GuardedClient(task_client, approvals, stop), cfg=cfg, browser=backend,
            tool=_GuardedTool(tool, approvals),
            prompt=task["prompt"], step_dir=store.task_dir(task_id), log_path=log_path,
        )
    except StopTask:
        pass
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
    finally:
        if backend is not None:
            backend.close()

    status, text = _outcome(approvals, stop, result, error)
    text = cfg.redact(text)
    _append_log(log_path, cfg, {"event": "worker_finish", "status": status, "result": text})
    store.finish(task_id, status, text)
    return status


def _outcome(approvals: DenyApprovals, stop: StopFlag, result: RunResult | None,
             error: str | None) -> tuple[str, str]:
    if approvals.denied:
        return NEEDS_APPROVAL, "Denied automatically (no approval in worker mode): " + " | ".join(
            approvals.denied)
    if result is None:
        if error is None and stop.requested:
            return FAILED, "interrupted"
        return FAILED, error or "stopped without a result"
    if result.status in (DONE, REFUSED):
        return result.status, result.text
    return FAILED, f"{result.status}: {result.text}"


def work(cfg: Config, client, store: TaskStore, stop: StopFlag,
         browser_factory=_launch_browser, desktop_factory=_open_desktop) -> None:
    """Claim and run queued tasks until a stop is requested."""
    while not stop.requested:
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
    work(cfg, anthropic.Anthropic(api_key=cfg.api_key), TaskStore(cfg.workspace_dir), stop)
    _say("worker stopped")
    return 0


def _say(message: str) -> None:
    print(message, file=sys.stderr, flush=True)
