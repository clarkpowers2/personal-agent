"""DESKTOP_ENABLED=false (the default). Subprocess is mocked; no app is ever started."""
from pathlib import Path
from types import SimpleNamespace
from xml.dom import minidom

import pytest

from src import cli
from src import desktop as desktop_module
from src.config import Config, ConfigError, load_config
from src.desktop import Desktop, DesktopDisabledError
from src.tasks import TaskStore
from src.worker import StopFlag, run_queued_task

MESSAGE = ("Desktop control is disabled. Set DESKTOP_ENABLED=true in .env only after the "
           "separate desktop user is in place.")
CALLS = {
    "screenshot": (), "click": (1, 2), "type_text": ("x",), "key": ("Return",),
    "scroll": (1, 2, 0, 1), "launch": ("mousepad",), "move": (1, 2), "mouse_down": (),
    "mouse_up": (), "drag": (1, 2, 3, 4), "hold_key": ("a", 1), "wait": (1,),
    "zoom": (0, 0, 10, 10), "active_window_title": (),
}


@pytest.fixture(autouse=True)
def nothing_runs(monkeypatch):
    def fail(*a, **kw):
        raise AssertionError("a disabled desktop must not run or wait for anything")
    for target in ("subprocess.run", "subprocess.Popen", "time.sleep"):
        module, name = target.split(".")
        monkeypatch.setattr(getattr(desktop_module, module), name, fail)


def env_file(tmp_path, text):
    path = tmp_path / "test.env"
    path.write_text(text)
    return path


@pytest.mark.parametrize("method", sorted(CALLS))
def test_every_desktop_method_raises_when_disabled(tmp_path, method):
    desktop = Desktop(Config(log_dir=tmp_path))
    with pytest.raises(DesktopDisabledError) as e:
        getattr(desktop, method)(*CALLS[method])
    assert str(e.value) == MESSAGE


def test_every_public_method_is_covered():
    public = {n for n, v in vars(Desktop).items() if not n.startswith("_") and callable(v)}
    assert public - {"close"} == set(CALLS)


@pytest.mark.parametrize("text,expected", [
    ("", False), ("DESKTOP_ENABLED=false\n", False), ("DESKTOP_ENABLED=FALSE\n", False),
    ("DESKTOP_ENABLED=true\n", True), ("DESKTOP_ENABLED=True\n", True),
])
def test_desktop_enabled_values(tmp_path, text, expected):
    assert load_config(env_file(tmp_path, text), require_key=False).desktop_enabled is expected


@pytest.mark.parametrize("line", ["DESKTOP_ENABLED=" + v for v in
                                  ("1", "0", "yes", "no", "on", "enabled", "")]
                         + ["DESKTOP_ENABLED"])
def test_desktop_enabled_rejects_other_values(tmp_path, line):
    with pytest.raises(ConfigError, match='DESKTOP_ENABLED in .env must be "true" or "false"'):
        load_config(env_file(tmp_path, line + "\n"), require_key=False)


def test_shell_variable_cannot_enable_the_desktop(monkeypatch, tmp_path):
    monkeypatch.setenv("DESKTOP_ENABLED", "true")
    assert load_config(env_file(tmp_path, ""), require_key=False).desktop_enabled is False


def never(*a, **kw):
    raise AssertionError("must not be called")


def test_worker_fails_desktop_task_without_starting_anything(tmp_path):
    cfg = Config(api_key="k", workspace_dir=tmp_path / "ws", log_dir=tmp_path / "logs")
    store = TaskStore(cfg.workspace_dir)
    store.create("x", status="queued", target="desktop")
    client = SimpleNamespace(messages=SimpleNamespace(create=never))
    task = store.claim_next_task()
    status = run_queued_task(task, cfg, client, store, StopFlag(),
                             browser_factory=never, desktop_factory=never)
    saved = store.get(task["id"])
    assert status == saved["status"] == "failed" and saved["result"] == "desktop disabled"


@pytest.mark.parametrize("command", ["submit", "run"])
def test_cli_fails_desktop_task_without_starting_anything(monkeypatch, tmp_path, command):
    cfg = Config(api_key="k", workspace_dir=tmp_path / "ws", log_dir=tmp_path / "logs")
    monkeypatch.setattr(cli, "load_config", lambda **kw: cfg)
    monkeypatch.setattr("src.browser.Browser.__init__", never)
    monkeypatch.setattr("src.desktop.Desktop.__init__", never)
    monkeypatch.setattr("anthropic.Anthropic", never)
    assert cli.main([command, "--target", "desktop", "x"]) == 1
    store = TaskStore(cfg.workspace_dir)
    (task,) = store.list()
    assert task["status"] == "failed" and task["result"] == "desktop disabled"
    assert store.claim_next_task() is None


def test_openbox_menu_is_empty():
    path = Path(__file__).resolve().parent.parent / "deploy" / "openbox" / "menu.xml"
    document = minidom.parse(str(path))
    assert document.documentElement.tagName == "openbox_menu"
    (menu,) = document.getElementsByTagName("menu")
    assert menu.getAttribute("id") == "root-menu"
    assert document.getElementsByTagName("item") == []
    assert [n for n in menu.childNodes if n.nodeType == n.ELEMENT_NODE] == []
