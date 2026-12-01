"""Desktop backend: a virtual X display driven with xdotool and scrot."""
from __future__ import annotations

import functools
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .approvals import is_blocked_app
from .config import Config, desktop_env

_BUTTONS = {"left": "1", "middle": "2", "right": "3"}
_KEY_ALIASES = {
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
    "tab": "Tab", "backspace": "BackSpace", "delete": "Delete", "space": "space",
    "page_down": "Page_Down", "pagedown": "Page_Down", "page_up": "Page_Up",
    "pageup": "Page_Up", "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End", "cmd": "super", "win": "super", "meta": "super",
}
TYPE_DELAY_MS = 50
# The only app that can be launched. It runs as the separate desktop user, and the sudoers
# rule names this exact path.
LAUNCHABLE_APP = "mousepad"
LAUNCHABLE_PATH = "/usr/bin/mousepad"
STOP_TIMEOUT = 10


DISABLED_MESSAGE = ("Desktop control is disabled. Set DESKTOP_ENABLED=true in .env only after "
                    "the separate desktop user is in place.")


class DesktopError(RuntimeError):
    pass


class DesktopDisabledError(DesktopError):
    pass


def _requires_enabled(method):
    @functools.wraps(method)
    def checked(self, *args, **kwargs):
        if not self.enabled:
            raise DesktopDisabledError(DISABLED_MESSAGE)
        return method(self, *args, **kwargs)

    return checked


def to_xdotool_key(name: str) -> str:
    parts = [p for p in name.replace(" ", "").split("+") if p] or [name]
    return "+".join(_KEY_ALIASES.get(p.lower(), p) for p in parts)


class Desktop:
    def __init__(self, cfg: Config):
        self.enabled = cfg.desktop_enabled
        self.display = cfg.display
        self.apps = cfg.desktop_apps
        self.run_as = cfg.desktop_run_as
        self._launched: list[subprocess.Popen] = []
        self.app_log_dir = Path(cfg.log_dir) / "apps"
        self._last = (640, 400)

    def _run(self, args: list[str], timeout: float = 30) -> subprocess.CompletedProcess:
        # Own session: Ctrl+C to the worker must not cut off the step in progress.
        return subprocess.run(args, env=desktop_env(self.display), capture_output=True,
                              text=True, timeout=timeout, start_new_session=True)

    def _checked(self, args: list[str], timeout: float = 30) -> str:
        done = self._run(args, timeout)
        # xdotool exits 0 for an unknown key name and only says so on stderr.
        if done.returncode != 0 or "No such key name" in done.stderr:
            raise DesktopError(f"{args[0]} failed: {done.stderr.strip()[:200]}")
        return done.stdout

    # --- required API -------------------------------------------------------
    @_requires_enabled
    def screenshot(self) -> bytes:
        return self._capture()

    def _capture(self, *options: str) -> bytes:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shot.png"
            self._checked(["scrot", *options, str(path)])
            data = path.read_bytes()
            path.unlink()
        return data

    @_requires_enabled
    def click(self, x: int, y: int, button: str = "left", count: int = 1,
              modifiers: list[str] | None = None) -> None:
        mods = [to_xdotool_key(m) for m in (modifiers or [])]
        self.move(x, y)
        repeat = ["--repeat", str(count)] if count > 1 else []
        for m in mods:
            self._checked(["xdotool", "keydown", "--", m])
        try:
            self._checked(["xdotool", "click", *repeat, _BUTTONS[button]])
        finally:
            for m in reversed(mods):
                self._checked(["xdotool", "keyup", "--", m])
        self._settle()

    @_requires_enabled
    def type_text(self, text: str) -> None:
        self._checked(["xdotool", "type", "--delay", str(TYPE_DELAY_MS), "--", text],
                      timeout=30 + len(text) * TYPE_DELAY_MS / 500)
        self._settle()

    @_requires_enabled
    def key(self, name: str, repeat: int = 1) -> None:
        options = ["--repeat", str(repeat)] if repeat > 1 else []
        self._checked(["xdotool", "key", *options, "--", to_xdotool_key(name)])
        self._settle()

    @_requires_enabled
    def scroll(self, x: int, y: int, dx: int, dy: int) -> None:
        """dx and dy are mouse-wheel notches; positive is right and down."""
        self.move(x, y)
        for amount, negative, positive in ((dy, "4", "5"), (dx, "6", "7")):
            if amount:
                self._checked(["xdotool", "click", "--repeat", str(abs(amount)),
                               negative if amount < 0 else positive])
        self._settle()

    @_requires_enabled
    def active_window_title(self) -> str:
        done = self._run(["xdotool", "getactivewindow", "getwindowname"])
        return done.stdout.rstrip("\n") if done.returncode == 0 else ""

    @_requires_enabled
    def launch(self, app: str) -> None:
        if is_blocked_app(app):
            message = (f"{app!r} is blocked: terminal emulators give shell access and are not "
                       "launched, even if listed in DESKTOP_APPS")
            print(f"[desktop] refused to launch: {message}", file=sys.stderr, flush=True)
            raise PermissionError(message)
        if app not in self.apps:
            raise PermissionError(f"{app!r} is not in DESKTOP_APPS")
        if app != LAUNCHABLE_APP:
            raise PermissionError(
                f"{app!r} cannot be launched: only {LAUNCHABLE_APP} runs as the desktop user")
        # Fixed argument list: nothing from the model reaches the command line.
        command = ["sudo", "-n", "-u", self.run_as, "--preserve-env=DISPLAY", LAUNCHABLE_PATH]
        self.app_log_dir.mkdir(parents=True, exist_ok=True)
        with open(self.app_log_dir / f"{LAUNCHABLE_APP}.log", "ab") as log:  # opened by us
            self._launched.append(subprocess.Popen(
                command, env=desktop_env(self.display), stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                cwd="/"))  # the desktop user cannot enter our directories
        self.wait(2)  # give the window time to appear

    def close(self) -> None:
        """Stop every app this object launched."""
        while self._launched:
            self._stop(self._launched.pop())

    def _stop(self, process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        try:
            # SIGTERM only: sudo passes it on to the app. Killing sudo outright would
            # leave the app running, because we cannot signal another user's process.
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=STOP_TIMEOUT)
        except ProcessLookupError:
            pass
        except (PermissionError, subprocess.TimeoutExpired) as e:
            print(f"[desktop] could not stop the app (process group {process.pid}): "
                  f"{type(e).__name__}", file=sys.stderr, flush=True)

    # --- extra primitives used by the computer tool --------------------------
    @_requires_enabled
    def move(self, x: int, y: int) -> None:
        self._checked(["xdotool", "mousemove", str(x), str(y)])
        self._last = (x, y)

    @_requires_enabled
    def mouse_down(self) -> None:
        self._checked(["xdotool", "mousedown", "1"])

    @_requires_enabled
    def mouse_up(self) -> None:
        self._checked(["xdotool", "mouseup", "1"])
        self._settle()

    @_requires_enabled
    def drag(self, x0: int, y0: int, x1: int, y1: int) -> None:
        self.move(x0, y0)
        self.mouse_down()
        self.move(x1, y1)
        self.mouse_up()

    @_requires_enabled
    def hold_key(self, name: str, seconds: float) -> None:
        k = to_xdotool_key(name)
        self._checked(["xdotool", "keydown", "--", k])
        try:
            self.wait(seconds)
        finally:
            self._checked(["xdotool", "keyup", "--", k])

    @_requires_enabled
    def wait(self, seconds: float) -> None:
        time.sleep(max(0.0, min(seconds, 300)))

    @_requires_enabled
    def zoom(self, x0: int, y0: int, x1: int, y1: int) -> bytes:
        region = f"{min(x0, x1)},{min(y0, y1)},{max(1, abs(x1 - x0))},{max(1, abs(y1 - y0))}"
        return self._capture("--autoselect", region)

    @property
    def cursor(self) -> tuple[int, int]:
        return self._last

    def _settle(self) -> None:
        self.wait(0.5)
