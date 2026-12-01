"""Launching as the separate desktop user. Popen is mocked: mousepad is never started."""
import signal
import subprocess

import pytest

from src import desktop as desktop_module
from src.config import Config, load_config
from src.desktop import Desktop

LAUNCH = ["sudo", "-n", "-u", "agentdesk", "--preserve-env=DISPLAY", "/usr/bin/mousepad"]


class FakeProcess:
    pid = 424242

    def __init__(self):
        self.returncode, self.hang = None, False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.hang:
            raise subprocess.TimeoutExpired("mousepad", timeout)
        self.returncode = -15


@pytest.fixture
def system(monkeypatch):
    """Records launches and signals; nothing real happens."""
    seen = {"popen": [], "signals": [], "processes": []}

    def popen(args, **kw):
        seen["popen"].append((args, kw))
        seen["processes"].append(FakeProcess())
        return seen["processes"][-1]

    monkeypatch.setattr(desktop_module.subprocess, "Popen", popen)
    monkeypatch.setattr(desktop_module.os, "killpg",
                        lambda pid, sig: seen["signals"].append((pid, sig)))
    monkeypatch.setattr(desktop_module.time, "sleep", lambda s: None)
    return seen


def make(tmp_path, **settings):
    return Desktop(Config(log_dir=tmp_path / "logs", desktop_enabled=True, **settings))


def test_exact_command_and_environment(system, tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-1234567890")
    make(tmp_path).launch("mousepad")
    ((args, kw),) = system["popen"]
    assert args == LAUNCH
    assert kw["env"]["DISPLAY"] == ":99"
    assert "WAYLAND_DISPLAY" not in kw["env"] and "ANTHROPIC_API_KEY" not in kw["env"]
    assert kw["start_new_session"] is True and "shell" not in kw
    assert kw["stdout"].name == str(tmp_path / "logs" / "apps" / "mousepad.log")
    assert kw["stderr"] == subprocess.STDOUT


def test_configured_user_and_display(system, tmp_path):
    make(tmp_path, desktop_run_as="otheruser", display=":42").launch("mousepad")
    ((args, kw),) = system["popen"]
    assert args == LAUNCH[:3] + ["otheruser"] + LAUNCH[4:]
    assert kw["env"]["DISPLAY"] == ":42"


@pytest.mark.parametrize("app", ["gedit", "xterm", "lxterminal", "x-terminal-emulator",
                                 "/usr/bin/mousepad", "mousepad /etc/passwd"])
@pytest.mark.parametrize("allowlisted", [False, True])
def test_everything_but_mousepad_is_refused(system, tmp_path, app, allowlisted):
    apps = ("mousepad", app) if allowlisted else ("mousepad",)
    with pytest.raises(PermissionError):
        make(tmp_path, desktop_apps=apps).launch(app)
    assert system["popen"] == []


def test_mousepad_removed_from_allowlist_is_refused(system, tmp_path):
    with pytest.raises(PermissionError, match="DESKTOP_APPS"):
        make(tmp_path, desktop_apps=()).launch("mousepad")
    assert system["popen"] == []


def test_close_terminates_each_launched_process_group_once(system, tmp_path):
    desktop = make(tmp_path)
    desktop.launch("mousepad")
    desktop.close()
    desktop.close()
    assert system["signals"] == [(424242, signal.SIGTERM)]


def test_close_leaves_exited_processes_alone(system, tmp_path):
    desktop = make(tmp_path)
    desktop.launch("mousepad")
    system["processes"][0].returncode = 0
    desktop.close()
    assert system["signals"] == []


def test_close_reports_an_app_that_will_not_stop(system, tmp_path, capsys):
    desktop = make(tmp_path)
    desktop.launch("mousepad")
    system["processes"][0].hang = True
    desktop.close()
    assert "could not stop" in capsys.readouterr().err
    assert system["signals"] == [(424242, signal.SIGTERM)]  # never SIGKILL


def test_run_as_comes_from_env_file_only(monkeypatch, tmp_path):
    monkeypatch.setenv("DESKTOP_RUN_AS", "root")
    env = tmp_path / "test.env"
    env.write_text("")
    assert load_config(env, require_key=False).desktop_run_as == "agentdesk"
    env.write_text("DESKTOP_RUN_AS=otheruser\n")
    assert load_config(env, require_key=False).desktop_run_as == "otheruser"
