from types import SimpleNamespace

import pytest

from src.approvals import Approvals
from src.computer_tool import DesktopComputerTool
from src.config import Config
from src.desktop import Desktop
from src.tasks import TaskStore
from src.worker import StopFlag, work

APPS = ("xterm", "mousepad")
PNG = b"\x89PNG\r\n\x1a\nfake"


class FakeDesktop:
    cursor = (0, 0)

    def __init__(self, title="", stop=None):
        self.title, self.stop = title, stop
        self.typed, self.keys, self.launched = [], [], []

    def active_window_title(self):
        return self.title

    def type_text(self, text):
        self.typed.append(text)

    def key(self, name, repeat=1):
        self.keys.append(name)

    def launch(self, app):
        if app not in APPS:
            raise PermissionError(app)
        self.launched.append(app)

    def screenshot(self):
        return PNG

    def close(self):
        if self.stop:
            self.stop.set()


def make(title, answer):
    asked = []

    def ask(q):
        asked.append(q)
        return answer

    desktop = FakeDesktop(title)
    return desktop, DesktopComputerTool(desktop, Approvals(ask=ask, desktop_apps=APPS)), asked


@pytest.mark.parametrize("title", ["Password", "Enter PASSWORD", "My Bank", "Payment details",
                                   "checkout - Shop"])
def test_sensitive_window_needs_approval(title):
    desktop, tool, asked = make(title, "n")
    out = tool.execute("type", {"text": "hunter2"})
    assert out.is_error and "Denied" in out.text and len(asked) == 1
    assert tool.execute("key", {"text": "Return"}).is_error
    assert desktop.typed == [] and desktop.keys == []
    assert "hunter2" not in str(out.logged_input)


@pytest.mark.parametrize("title", ["Terminal", "XTERM", "Debug Console", "PowerShell",
                                   "user@host: bash", "sh"])
def test_terminal_window_needs_approval(title):
    desktop, tool, asked = make(title, "n")
    assert tool.execute("type", {"text": "cat .env\n"}).is_error
    assert tool.execute("key", {"text": "Return"}).is_error
    assert tool.execute("hold_key", {"text": "a", "duration": 1}).is_error
    assert len(asked) == 3 and desktop.typed == [] and desktop.keys == []


@pytest.mark.parametrize("answer", ["n", "y"])
def test_xterm_in_allowlist_still_needs_approval_and_never_launches(answer, tmp_path,
                                                                    monkeypatch):
    started, asked = [], []
    monkeypatch.setattr("src.desktop.subprocess.Popen", lambda *a, **kw: started.append(a))
    approvals = Approvals(ask=lambda q: asked.append(q) or answer, desktop_apps=APPS)
    cfg = Config(log_dir=tmp_path, desktop_apps=APPS, desktop_enabled=True)
    desktop = Desktop(cfg)  # the real launcher
    out = DesktopComputerTool(desktop, approvals).execute("launch", {"app": "xterm"})
    assert out.is_error and len(asked) == 1 and started == []


def test_sensitive_window_allowed_with_y():
    desktop, tool, _ = make("Password", "y")
    assert not tool.execute("type", {"text": "abc"}).is_error
    assert desktop.typed == ["abc"]


def test_ordinary_window_and_allowed_app_need_no_approval():
    desktop, tool, asked = make("Untitled 1 - Mousepad", "n")
    assert not tool.execute("type", {"text": "ls"}).is_error
    assert not tool.execute("launch", {"app": "mousepad"}).is_error
    assert asked == [] and desktop.launched == ["mousepad"]


@pytest.mark.parametrize("answer", ["n", "y"])
def test_disallowed_app_needs_approval_and_never_launches(answer):
    desktop, tool, asked = make("", answer)
    assert tool.execute("launch", {"app": "gedit"}).is_error
    assert len(asked) == 1 and desktop.launched == []


@pytest.mark.parametrize("title,name,inp,expected", [
    ("Password", "type", {"text": "hunter2"}, "sensitive window: Password"),
    ("", "launch", {"app": "gedit"}, "not in DESKTOP_APPS: 'gedit'"),
    ("", "launch", {"app": "xterm"}, "terminal emulators give shell access"),
    ("Terminal", "type", {"text": "hunter2"}, "sensitive window: Terminal"),
])
def test_worker_marks_needs_approval(tmp_path, title, name, inp, expected):
    cfg = Config(api_key="k", workspace_dir=tmp_path / "ws", log_dir=tmp_path / "logs",
                 desktop_enabled=True)
    store = TaskStore(cfg.workspace_dir)
    task_id = store.create("x", status="queued", target="desktop")
    stop = StopFlag()
    desktop = FakeDesktop(title, stop)
    block = SimpleNamespace(type="tool_use", id="a", name=name, input=inp)
    reply = SimpleNamespace(content=[block], stop_reason="tool_use", usage=None)
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: reply))
    work(cfg, client, store, stop, desktop_factory=lambda c, a: desktop)
    task = store.get(task_id)
    assert task["status"] == "needs_approval" and expected in task["result"]
    assert desktop.typed == [] and desktop.launched == []
    assert "hunter2" not in (tmp_path / "logs" / f"{task_id}.jsonl").read_text()
