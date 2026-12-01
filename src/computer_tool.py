"""Maps Anthropic computer-use tool calls onto browser.py.

Tool type verified against the current docs
(platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool):
  * type "computer_toolset_20260801" - GA, NO beta header, no name/display size.
  * claude-sonnet-5-5 supports it; the older computer_20251124 returns 400 for it.
  * Each member call is a tool_use whose `name` is the member (left_click, type, ...)
    with toolset_name "computer"; every tool_result must echo toolset_name.

The toolset has no navigation member (headless Chromium has no URL bar), so a small
custom `navigate` tool is declared next to it.
"""
from __future__ import annotations

from dataclasses import dataclass

from .approvals import Approvals, has_payment_words
from .browser import Browser

TOOLSET_NAME = "computer"
TOOLSET = {"type": "computer_toolset_20260801"}
NAVIGATE_TOOL = {
    "name": "navigate",
    "description": "Load a URL in the browser (the browser has no address bar). "
                   "Use a full URL including https://.",
    "input_schema": {
        "type": "object",
        "properties": {"url": {"type": "string", "description": "Full URL to open"}},
        "required": ["url"],
    },
}
TOOLS = [TOOLSET, NAVIGATE_TOOL]

SCROLL_PX = 100  # pixels per scroll "click"


@dataclass
class Outcome:
    text: str = "OK"
    image: bytes | None = None
    is_error: bool = False
    logged_input: dict | None = None  # sanitized copy of input for logs


class ComputerTool:
    def __init__(self, browser: Browser, approvals: Approvals):
        self.b = browser
        self.a = approvals

    # ------------------------------------------------------------------
    def execute(self, name: str, inp: dict) -> Outcome:
        inp = dict(inp or {})
        out = Outcome(logged_input=dict(inp))
        try:
            handler = getattr(self, f"_do_{name}", None)
            if handler is None:
                return Outcome(f"Unknown tool: {name}", is_error=True, logged_input=out.logged_input)
            res = handler(inp, out)
            if res is not None:
                out.text = res.text
                out.image = res.image
                out.is_error = res.is_error
            return out
        except Exception as e:  # report to the model instead of crashing the loop
            out.text = f"Error: {type(e).__name__}: {str(e)[:300]}"
            out.is_error = True
            return out

    # --- helpers -------------------------------------------------------
    @staticmethod
    def _xy(inp, default):
        c = inp.get("coordinate")
        return (int(c[0]), int(c[1])) if c else default

    def _denied(self, what: str) -> Outcome:
        return Outcome(f"Denied by user: {what} was NOT performed.", is_error=True)

    def _click(self, inp, button="left", count=1) -> Outcome | None:
        x, y = self._xy(inp, self.b.cursor)
        form = self.b.form_summary_at(x, y)
        if form and has_payment_words(form):
            if not self.a.check_payment_submit(form):
                return self._denied("form submission")
        mods = [m for m in (inp.get("text") or "").split("+") if m]
        self.b.click(x, y, button=button, count=count, modifiers=mods)
        return None

    # --- members ---------------------------------------------------------
    def _do_navigate(self, inp, out):
        url = inp.get("url", "")
        if not url:
            return Outcome("navigate requires a url", is_error=True)
        try:
            self.b.goto(url)
        except Exception as e:
            msg = str(e)
            if "BLOCKED_BY_CLIENT" in msg or "blockedbyclient" in msg.lower():
                return self._denied(f"navigation to {url}")
            raise
        return Outcome(f"Loaded {self.b.url}")

    def _do_screenshot(self, inp, out):
        return Outcome("Screenshot", image=self.b.screenshot())

    def _do_zoom(self, inp, out):
        r = inp["region"]
        return Outcome("Zoomed", image=self.b.zoom(*[int(v) for v in r]))

    def _do_left_click(self, inp, out):
        return self._click(inp)

    def _do_right_click(self, inp, out):
        return self._click(inp, button="right")

    def _do_middle_click(self, inp, out):
        return self._click(inp, button="middle")

    def _do_double_click(self, inp, out):
        return self._click(inp, count=2)

    def _do_triple_click(self, inp, out):
        return self._click(inp, count=3)

    def _do_left_click_drag(self, inp, out):
        sx, sy = self._xy({"coordinate": inp.get("start_coordinate")}, self.b.cursor)
        ex, ey = self._xy(inp, self.b.cursor)
        self.b.drag(sx, sy, ex, ey)

    def _do_mouse_move(self, inp, out):
        self.b.move(*self._xy(inp, self.b.cursor))

    def _do_left_mouse_down(self, inp, out):
        self.b.mouse_down()

    def _do_left_mouse_up(self, inp, out):
        self.b.mouse_up()

    def _do_cursor_position(self, inp, out):
        x, y = self.b.cursor
        return Outcome(f"X={x},Y={y}")

    def _do_scroll(self, inp, out):
        x, y = self._xy(inp, (640, 400))
        amount = int(inp.get("scroll_amount", 3)) * SCROLL_PX
        dx, dy = {
            "up": (0, -amount), "down": (0, amount),
            "left": (-amount, 0), "right": (amount, 0),
        }.get(inp.get("scroll_direction", "down"), (0, amount))
        self.b.scroll(x, y, dx, dy)

    def _do_type(self, inp, out):
        text = inp.get("text", "")
        if self.b.active_is_password():
            # never put a typed password into logs
            out.logged_input = {"text": f"<{len(text)} chars, password field>"}
            if not self.a.check_password_typing():
                return self._denied("typing into the password field")
        if "\n" in text:
            form = self.b.focused_form_summary()
            if form and has_payment_words(form) and not self.a.check_payment_submit(form):
                return self._denied("form submission")
        self.b.type_text(text)

    def _do_key(self, inp, out):
        keyname = inp.get("text", "")
        if keyname.lower().replace(" ", "") in ("return", "enter", "kp_enter"):
            form = self.b.focused_form_summary()
            if form and has_payment_words(form) and not self.a.check_payment_submit(form):
                return self._denied("form submission")
        self.b.key(keyname, repeat=max(1, min(int(inp.get("repeat", 1)), 100)))

    def _do_hold_key(self, inp, out):
        self.b.hold_key(inp.get("text", ""), float(inp.get("duration", 1)))

    def _do_wait(self, inp, out):
        self.b.wait(float(inp.get("duration", 1)))
