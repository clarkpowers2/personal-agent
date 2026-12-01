"""Desktop backend with subprocess mocked: nothing here touches a real display."""
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import desktop as desktop_module
from src.computer_tool import DESKTOP_TOOLS
from src.config import Config, load_config
from src.desktop import Desktop
from src.tasks import TaskStore
from src.worker import StopFlag, work

PNG = b"\x89PNG\r\n\x1a\nfake"
LAUNCH = ["sudo", "-n", "-u", "agentdesk", "--preserve-env=DISPLAY", "/usr/bin/mousepad"]


@pytest.fixture
def calls(monkeypatch):
    """Records every command as (args, kwargs); scrot writes a fake PNG."""
    seen = []

    def run(args, **kw):
        seen.append((args, kw))
        if args[0] == "scrot":
            Path(args[-1]).write_bytes(PNG)
        return subprocess.CompletedProcess(args, 0, stdout="My Window\n", stderr="")

    def popen(args, **kw):
        seen.append((args, kw))
        return SimpleNamespace(pid=999999, poll=lambda: 0)  # already exited

    monkeypatch.setattr(desktop_module.subprocess, "run", run)
    monkeypatch.setattr(desktop_module.subprocess, "Popen", popen)
    monkeypatch.setattr(desktop_module.time, "sleep", lambda s: None)
    return seen


@pytest.fixture
def desktop(tmp_path):
    return Desktop(Config(log_dir=tmp_path / "logs", desktop_enabled=True))


def argv(calls):
    return [args for args, _ in calls]


def test_screenshot_uses_scrot_and_deletes_the_file(calls, desktop):
    assert desktop.screenshot() == PNG
    (args,) = argv(calls)
    assert args[0] == "scrot" and len(args) == 2 and args[1].endswith("shot.png")
    assert not Path(args[1]).exists()


def test_xdotool_argument_lists(calls, desktop):
    desktop.click(10, 20)
    desktop.click(1, 2, button="right")
    desktop.type_text("echo hello; $(rm -rf /)")
    desktop.key("ctrl+s")
    desktop.key("enter")
    desktop.scroll(5, 6, 0, 3)
    desktop.scroll(5, 6, -2, -1)
    assert desktop.active_window_title() == "My Window"
    assert argv(calls) == [
        ["xdotool", "mousemove", "10", "20"], ["xdotool", "click", "1"],
        ["xdotool", "mousemove", "1", "2"], ["xdotool", "click", "3"],
        ["xdotool", "type", "--delay", "50", "--", "echo hello; $(rm -rf /)"],
        ["xdotool", "key", "--", "ctrl+s"],
        ["xdotool", "key", "--", "Return"],
        ["xdotool", "mousemove", "5", "6"], ["xdotool", "click", "--repeat", "3", "5"],
        ["xdotool", "mousemove", "5", "6"], ["xdotool", "click", "--repeat", "1", "4"],
        ["xdotool", "click", "--repeat", "2", "6"],
        ["xdotool", "getactivewindow", "getwindowname"],
    ]
    assert all("shell" not in kw for _, kw in calls)


def test_no_active_window_gives_empty_title(monkeypatch, desktop):
    monkeypatch.setattr(desktop_module.subprocess, "run",
                        lambda a, **kw: subprocess.CompletedProcess(a, 1, stdout="", stderr="x"))
    assert desktop.active_window_title() == ""


def test_launch_allowed_app_detached_with_log(calls, desktop, tmp_path):
    desktop.launch("mousepad")
    ((args, kw),) = calls
    assert args == LAUNCH and kw["start_new_session"] is True and "shell" not in kw
    assert (tmp_path / "logs" / "apps" / "mousepad.log").exists()


@pytest.mark.parametrize("app", ["gedit", "/usr/bin/xterm", "xterm -e sh", ""])
def test_launch_rejects_app_outside_allowlist(calls, desktop, app):
    with pytest.raises(PermissionError):
        desktop.launch(app)
    assert calls == []


@pytest.mark.parametrize("app", ["xterm", "/usr/bin/xterm"])
def test_launch_rejects_xterm_even_if_allowlisted(calls, tmp_path, capsys, app):
    desktop = Desktop(Config(log_dir=tmp_path / "logs", desktop_apps=(app, "mousepad"),
                             desktop_enabled=True))
    with pytest.raises(PermissionError, match="terminal emulators"):
        desktop.launch(app)
    assert calls == []
    assert "refused to launch" in capsys.readouterr().err


def test_commands_never_see_host_display_or_api_key(calls, desktop, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-1234567890")
    desktop.screenshot()
    desktop.launch("mousepad")
    for _, kw in calls:
        env = kw["env"]
        assert env["DISPLAY"] == ":99"
        assert "WAYLAND_DISPLAY" not in env and "ANTHROPIC_API_KEY" not in env


def test_display_setting_ignores_the_shell(monkeypatch, tmp_path):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv("DESKTOP_APPS", raising=False)
    cfg = load_config(tmp_path / "none.env", require_key=False)
    assert cfg.display == ":99" and cfg.desktop_apps == ("mousepad",)
    env_file = tmp_path / "my.env"
    env_file.write_text("DISPLAY=:42\n")
    assert load_config(env_file, require_key=False).display == ":42"


def test_old_database_gains_target_column(tmp_path):
    with sqlite3.connect(tmp_path / "tasks.db") as c:
        c.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT "
                  "NOT NULL, status TEXT NOT NULL, prompt TEXT NOT NULL, result TEXT)")
        c.execute("INSERT INTO tasks VALUES (1, 't', 'done', 'old', 'r')")
    store = TaskStore(tmp_path)
    old = store.get(1)
    assert old["prompt"] == "old" and old["target"] == "browser"
    new = TaskStore(tmp_path).create("new", target="desktop")
    assert store.get(new)["target"] == "desktop"


def test_worker_runs_desktop_task_with_launch(calls, tmp_path):
    """launch results must not carry toolset_name, and the loop itself stays unchanged."""
    cfg = Config(api_key="k", workspace_dir=tmp_path / "ws", log_dir=tmp_path / "logs",
                 desktop_enabled=True)
    store = TaskStore(cfg.workspace_dir)
    task_id = store.create("open an editor", status="queued", target="desktop")
    stop, requests = StopFlag(), []

    def create(**kw):
        requests.append(kw)
        if len(requests) == 1:
            blocks = [
                SimpleNamespace(type="tool_use", id="a", name="launch", input={"app": "mousepad"}),
                SimpleNamespace(type="tool_use", id="b", name="screenshot", input={},
                                toolset_name="computer"),
            ]
            return SimpleNamespace(content=blocks, stop_reason="tool_use", usage=None)
        stop.set()
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="ok")],
                               stop_reason="end_turn", usage=None)

    work(cfg, SimpleNamespace(messages=SimpleNamespace(create=create)), store, stop)
    assert store.get(task_id)["status"] == "done"
    assert requests[1]["tools"] == DESKTOP_TOOLS and "desktop" in requests[1]["system"]
    results = [b for b in requests[1]["messages"][2]["content"] if b["type"] == "tool_result"]
    assert "toolset_name" not in results[0]
    assert results[1]["toolset_name"] == "computer"
    assert LAUNCH in argv(calls)
