"""Headless system Chromium via Playwright (sync API). Headed mode paints blank here."""
from __future__ import annotations

import time
from typing import Callable

from playwright.sync_api import sync_playwright

VIEWPORT = {"width": 1280, "height": 800}

_KEY_MAP = {
    "return": "Enter", "enter": "Enter", "esc": "Escape", "escape": "Escape",
    "ctrl": "Control", "control": "Control", "alt": "Alt", "shift": "Shift",
    "super": "Meta", "cmd": "Meta", "meta": "Meta", "win": "Meta",
    "space": "Space", "tab": "Tab", "backspace": "Backspace", "delete": "Delete",
    "page_down": "PageDown", "pagedown": "PageDown", "next": "PageDown",
    "page_up": "PageUp", "pageup": "PageUp", "prior": "PageUp",
    "home": "Home", "end": "End", "insert": "Insert",
    "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight",
}


def to_playwright_key(name: str) -> str:
    """Translate xdotool-style names ('ctrl+s', 'Return') to Playwright's."""
    parts = [p for p in name.replace(" ", "").split("+") if p] or [name]
    out = []
    for p in parts:
        out.append(_KEY_MAP.get(p.lower(), p))
    return "+".join(out)


_FORM_JS = """
(form) => {
  const bits = [form.innerText || '', form.action || '', form.id || '', form.className || ''];
  for (const el of form.querySelectorAll('input,select,textarea,button')) {
    bits.push(el.name || '', el.id || '', el.getAttribute('autocomplete') || '',
              el.placeholder || '', el.getAttribute('aria-label') || '',
              el.tagName === 'BUTTON' || el.type === 'submit' ? (el.innerText || el.value || '') : '');
  }
  return bits.join(' ').replace(/\\s+/g, ' ').trim();
}
"""

_ACTIVE_PASSWORD_JS = """
() => {
  let el = document.activeElement;
  while (el && el.shadowRoot && el.shadowRoot.activeElement) el = el.shadowRoot.activeElement;
  return !!(el && el.tagName === 'INPUT' && (el.type || '').toLowerCase() === 'password');
}
"""


class Browser:
    def __init__(self, chromium_path: str = "/usr/bin/chromium",
                 nav_guard: Callable[[str], bool] | None = None):
        self._nav_guard = nav_guard
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(
                executable_path=chromium_path,
                headless=True,
                args=["--no-sandbox", "--disable-gpu"],
            )
            self._context = self._browser.new_context(viewport=dict(VIEWPORT))
            self._context.route("**/*", self._route)
            self.page = self._context.new_page()
        except Exception:
            self._pw.stop()
            raise
        self._last = (VIEWPORT["width"] // 2, VIEWPORT["height"] // 2)

    # --- navigation guard ---------------------------------------------------
    def _route(self, route, request):
        try:
            is_main_nav = (
                self._nav_guard is not None
                and request.is_navigation_request()
                and request.resource_type == "document"
                and request.frame == self.page.main_frame
            )
        except Exception:
            is_main_nav = False
        if is_main_nav and not self._nav_guard(request.url):
            route.abort("blockedbyclient")
            return
        route.continue_()

    # --- required API -------------------------------------------------------
    def goto(self, url: str) -> None:
        self.page.goto(url, wait_until="load", timeout=30000)

    def screenshot(self) -> bytes:
        return self.page.screenshot(type="png")

    def click(self, x: int, y: int, button: str = "left", count: int = 1,
              modifiers: list[str] | None = None) -> None:
        mods = [to_playwright_key(m) for m in (modifiers or [])]
        for m in mods:
            self.page.keyboard.down(m)
        try:
            self.page.mouse.click(x, y, button=button, click_count=count)
        finally:
            for m in reversed(mods):
                self.page.keyboard.up(m)
        self._last = (x, y)
        self._settle()

    def type_text(self, text: str) -> None:
        self.page.keyboard.type(text)
        self._settle()

    def key(self, name: str, repeat: int = 1) -> None:
        k = to_playwright_key(name)
        for _ in range(repeat):
            self.page.keyboard.press(k)
        self._settle()

    def scroll(self, x: int, y: int, dx: int, dy: int) -> None:
        self.page.mouse.move(x, y)
        self.page.mouse.wheel(dx, dy)
        self._last = (x, y)
        self._settle()

    def close(self) -> None:
        for fn in (self._context.close, self._browser.close, self._pw.stop):
            try:
                fn()
            except Exception:
                pass

    # --- extra primitives used by the computer tool --------------------------
    def move(self, x: int, y: int) -> None:
        self.page.mouse.move(x, y)
        self._last = (x, y)

    def mouse_down(self) -> None:
        self.page.mouse.down()

    def mouse_up(self) -> None:
        self.page.mouse.up()
        self._settle()

    def drag(self, x0: int, y0: int, x1: int, y1: int) -> None:
        self.page.mouse.move(x0, y0)
        self.page.mouse.down()
        self.page.mouse.move(x1, y1, steps=10)
        self.page.mouse.up()
        self._last = (x1, y1)
        self._settle()

    def hold_key(self, name: str, seconds: float) -> None:
        k = to_playwright_key(name)
        self.page.keyboard.down(k)
        time.sleep(max(0.0, min(seconds, 300)))
        self.page.keyboard.up(k)

    def wait(self, seconds: float) -> None:
        time.sleep(max(0.0, min(seconds, 300)))

    def zoom(self, x0: int, y0: int, x1: int, y1: int) -> bytes:
        clip = {"x": min(x0, x1), "y": min(y0, y1),
                "width": max(1, abs(x1 - x0)), "height": max(1, abs(y1 - y0))}
        return self.page.screenshot(type="png", clip=clip)

    @property
    def cursor(self) -> tuple[int, int]:
        return self._last

    @property
    def url(self) -> str:
        return self.page.url

    def _settle(self) -> None:
        try:
            self.page.wait_for_load_state("load", timeout=3000)
        except Exception:
            pass

    # --- page inspection for approvals -----------------------------------------
    def active_is_password(self) -> bool:
        try:
            return bool(self.page.evaluate(_ACTIVE_PASSWORD_JS))
        except Exception:
            return False

    def form_summary_at(self, x: int, y: int) -> str | None:
        """Text describing the form if (x,y) is a submit control inside a form."""
        try:
            return self.page.evaluate(
                """([x, y, fnSrc]) => {
                  const fn = eval(fnSrc);
                  let el = document.elementFromPoint(x, y);
                  const ctl = el && el.closest('button,input,[role=button]');
                  if (!ctl || !ctl.form) return null;
                  const t = (ctl.type || '').toLowerCase();
                  const submits = (ctl.tagName === 'BUTTON' && t !== 'button' && t !== 'reset')
                                  || t === 'submit' || t === 'image';
                  return submits ? fn(ctl.form) : null;
                }""",
                [x, y, _FORM_JS],
            )
        except Exception:
            return None

    def focused_form_summary(self) -> str | None:
        """Text describing the form containing the focused element, if any."""
        try:
            return self.page.evaluate(
                """(fnSrc) => {
                  const fn = eval(fnSrc);
                  const el = document.activeElement;
                  return el && el.form ? fn(el.form) : null;
                }""",
                _FORM_JS,
            )
        except Exception:
            return None
