"""Headless system Chromium via Playwright (sync API). Headed mode paints blank here."""
from __future__ import annotations

import html
import time
from typing import Callable
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import sync_playwright

VIEWPORT = {"width": 1280, "height": 800}
MAX_REDIRECTS = 20  # what Chromium itself allows in a chain
REDIRECT_MARK = "data-agent-redirect"
NAV_GRACE_MS = 100  # lets a navigation an action has just started reach the route handler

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


class FormDataDropped(RuntimeError):
    """A 307/308 answered a form post; following it here would lose the posted data."""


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


def _origin(url: str) -> str:
    """Scheme and host only: paths and queries can carry secrets."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}"[:80]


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
        self._redirects = 0  # consecutive redirects answered, to stop loops
        self._fetching = 0   # guarded page loads still waiting for a response
        self._dropped: str | None = None  # a refused form redirect not yet reported

    # --- navigation guard ---------------------------------------------------
    @staticmethod
    def _is_top_level_navigation(request) -> bool:
        if not (request.is_navigation_request() and request.resource_type == "document"):
            return False
        try:
            return request.frame.parent_frame is None  # the top frame of any tab
        except Exception:
            return True  # a popup's first request: its frame does not exist yet

    def _route(self, route, request):
        try:
            is_main_nav = self._nav_guard is not None and self._is_top_level_navigation(request)
        except Exception:
            is_main_nav = self._nav_guard is not None  # when unsure, check rather than skip
        if is_main_nav and not self._nav_guard(request.url):
            route.abort("blockedbyclient")
            return
        if is_main_nav and request.url.lower().startswith(("http://", "https://")):
            self._guarded_fetch(route, request)
            return
        route.continue_()

    def _guarded_fetch(self, route, request) -> None:
        """Load a page without letting Chromium follow redirects by itself.

        Chromium follows an HTTP redirect inside one request, so this handler would never
        see where it leads, and a fulfilled redirect is followed the same way. A redirect
        is therefore answered with a page that moves the browser on. That is a new
        navigation, so it comes back through the guard like any other.
        """
        self._fetching += 1
        try:
            response = route.fetch(max_redirects=0)
        except Exception:
            route.abort("failed")  # never fall back to a request that could follow it
            return
        finally:
            self._fetching -= 1
        location = response.headers.get("location")
        if 300 <= response.status < 400 and location:
            target = urljoin(request.url, location)
            if response.status in (307, 308) and request.method not in ("GET", "HEAD"):
                # These ask for the same method and body again, which the page below cannot do.
                self._redirects = 0
                self._dropped = (
                    f"HTTP {response.status} redirect would drop the form data, so it was not "
                    f"followed. {_origin(request.url)} received the form; the redirect target "
                    f"{_origin(target)} did not. Do not treat it as submitted.")
                route.abort("aborted")  # leaves the current page where it is
                return
            self._redirects += 1
            if (not target.lower().startswith(("http://", "https://"))
                    or self._redirects > MAX_REDIRECTS):
                route.abort("blockedbyclient")
                return
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=(
                f'<!doctype html><html {REDIRECT_MARK}><meta http-equiv="refresh" content="0;url='
                + html.escape(target, quote=True) + '"></html>'))
            return
        self._redirects = 0
        route.fulfill(response=response)

    def check_form_redirect(self, timeout: float = 30.0) -> None:
        """Raise FormDataDropped if a form post has run into a 307/308 since the last check."""
        deadline = time.monotonic() + timeout
        try:
            self.page.wait_for_timeout(NAV_GRACE_MS)
            while self._fetching and time.monotonic() < deadline:
                self.page.wait_for_timeout(50)
        except Exception:
            pass  # a closed page has nothing more to deliver
        message, self._dropped = self._dropped, None
        if message:
            raise FormDataDropped(message)

    # --- required API -------------------------------------------------------
    def goto(self, url: str) -> None:
        self.page.goto(url, wait_until="load", timeout=30000)
        self._follow_redirects()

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
        self._follow_redirects()

    def _follow_redirects(self, timeout: float = 30.0) -> None:
        """Wait while a redirect is being followed, so callers see the page it leads to."""
        deadline = time.monotonic() + timeout
        errors = 0
        while time.monotonic() < deadline:
            try:
                redirecting = self.page.evaluate(
                    f"document.documentElement.hasAttribute('{REDIRECT_MARK}')")
                errors = 0
            except Exception:
                errors += 1  # the page may be changing under us; a closed one is not
                redirecting = errors < 40
            if not redirecting:
                try:
                    self.page.wait_for_load_state("load", timeout=3000)
                except Exception:
                    pass
                return
            time.sleep(0.05)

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
