import builtins
from types import SimpleNamespace

import pytest

from src.config import Config
from src.tasks import TaskStore
from src.worker import StopFlag, work

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


class FakeBrowser:
    cursor = (0, 0)

    def __init__(self, stop):
        self.stop = stop
        self.typed = []
        self.closed = False

    def screenshot(self):
        return PNG

    def active_is_password(self):
        return True

    def type_text(self, text):
        self.typed.append(text)

    def close(self):
        self.closed = True
        self.stop.set()  # the test queues one task: leave the worker loop after it


class ScriptedClient:
    """Returns the scripted responses; can request a stop while a step is in flight."""

    def __init__(self, stop, responses, stop_during_call=False):
        self.stop, self.responses = stop, list(responses)
        self.stop_during_call = stop_during_call
        self.calls = 0
        self.messages = self

    def create(self, **kw):
        self.calls += 1
        response = self.responses.pop(0)
        if self.stop_during_call:
            self.stop.set()
        return response


def say(text):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)],
                           stop_reason="end_turn", usage=None)


def use(name, inp):
    block = SimpleNamespace(type="tool_use", id="toolu_1", name=name, input=inp,
                            toolset_name="computer")
    return SimpleNamespace(content=[block], stop_reason="tool_use", usage=None)


@pytest.fixture(autouse=True)
def no_terminal(monkeypatch):
    def fail(*a):
        raise AssertionError("worker tried to read from the terminal")
    monkeypatch.setattr(builtins, "input", fail)


def run_one(tmp_path, responses, **client_args):
    cfg = Config(api_key="sk-test-1234567890", max_steps=5,
                 workspace_dir=tmp_path / "ws", log_dir=tmp_path / "logs")
    store = TaskStore(cfg.workspace_dir)
    task_id = store.create("do it", status="queued")
    stop = StopFlag()
    browser = FakeBrowser(stop)
    client = ScriptedClient(stop, responses, **client_args)
    work(cfg, client, store, stop, browser_factory=lambda c, a: browser)
    return store.get(task_id), client, browser


def test_queued_task_marked_done(tmp_path):
    task, _, browser = run_one(tmp_path, [say("Example Domain")])
    assert task["status"] == "done" and task["result"] == "Example Domain"
    assert browser.closed


def test_approval_marks_needs_approval_without_blocking(tmp_path):
    task, client, browser = run_one(
        tmp_path, [use("type", {"text": "hunter2"}), say("must not be requested")])
    assert task["status"] == "needs_approval"
    assert "PASSWORD" in task["result"]
    assert client.calls == 1  # task stopped at the denial
    assert browser.typed == [] and browser.closed
    assert "hunter2" not in (tmp_path / "logs" / f"{task['id']}.jsonl").read_text()


def test_stop_request_finishes_step_then_fails_task(tmp_path):
    task, client, browser = run_one(
        tmp_path, [use("screenshot", {}), say("must not be requested")], stop_during_call=True)
    assert task["status"] == "failed" and task["result"] == "interrupted"
    assert client.calls == 1 and browser.closed
    assert (tmp_path / "ws" / "tasks" / str(task["id"]) / "step-001.png").exists()
