"""Maps Anthropic computer-use tool calls onto browser.py (default) or desktop.py.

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

from .approvals import Approvals, has_payment_words, is_sensitive_title
from .browser import Browser
from .desktop import Desktop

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

LAUNCH_TOOL = {
    "name": "launch",
    "description": "Start a desktop application by its program name, without arguments.",
    "input_schema": {
        "type": "object",
        "properties": {"app": {"type": "string", "description": "Program name, e.g. xterm"}},
        "required": ["app"],
    },
}
DESKTOP_TOOLS = [TOOLSET, LAUNCH_TOOL]
DESKTOP_SYSTEM_PROMPT = (
    "You control a Linux desktop on a 1280x800 virtual display through the computer tools. "
    "To start an application use the `launch` tool with its program name; a terminal is "
    "xterm. Apps you may start without approval: {apps}. If asked for another app, call "
    "`launch` with that name anyway and let the approval system decide. "
    "Take a screenshot to see the screen. Do not enter passwords or payment details unless "
    "the task explicitly requires it; some actions need human approval and may be denied. "
    "When finished, reply with a concise plain-text answer."
)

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
            check = getattr(getattr(self, "b", None), "check_form_redirect", None)
            if check is not None:
                check()  # a form post that hit a 307/308 fails this step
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


class DesktopComputerTool(ComputerTool):
    """The same computer-use actions, performed on the virtual desktop."""

    def __init__(self, desktop: Desktop, approvals: Approvals):
        self.d = desktop
        self.a = approvals

    # --- helpers -------------------------------------------------------
    def _click(self, inp, button="left", count=1) -> None:
        x, y = self._xy(inp, self.d.cursor)
        mods = [m for m in (inp.get("text") or "").split("+") if m]
        self.d.click(x, y, button=button, count=count, modifiers=mods)

    def _gate_keyboard(self, out, logged: str | None = None) -> Outcome | None:
        """Ask before any keyboard input goes to a sensitive window."""
        title = self.d.active_window_title()
        if is_sensitive_title(title) and logged is not None:
            out.logged_input = {**out.logged_input, "text": logged}
        if not self.a.check_window_typing(title):
            return self._denied("keyboard input to the sensitive window")
        return None

    # --- members that differ from the browser ----------------------------
    def _do_navigate(self, inp, out):
        return Outcome("Unknown tool: navigate", is_error=True)

    def _do_launch(self, inp, out):
        app = str(inp.get("app", "")).strip()
        if not app:
            return Outcome("launch requires an app", is_error=True)
        if not self.a.check_launch(app):
            return self._denied(f"launching {app}")
        self.d.launch(app)
        return Outcome(f"Launched {app}")

    def _do_screenshot(self, inp, out):
        return Outcome("Screenshot", image=self.d.screenshot())

    def _do_zoom(self, inp, out):
        r = inp["region"]
        return Outcome("Zoomed", image=self.d.zoom(*[int(v) for v in r]))

    def _do_left_click_drag(self, inp, out):
        sx, sy = self._xy({"coordinate": inp.get("start_coordinate")}, self.d.cursor)
        ex, ey = self._xy(inp, self.d.cursor)
        self.d.drag(sx, sy, ex, ey)

    def _do_mouse_move(self, inp, out):
        self.d.move(*self._xy(inp, self.d.cursor))

    def _do_left_mouse_down(self, inp, out):
        self.d.mouse_down()

    def _do_left_mouse_up(self, inp, out):
        self.d.mouse_up()

    def _do_cursor_position(self, inp, out):
        x, y = self.d.cursor
        return Outcome(f"X={x},Y={y}")

    def _do_scroll(self, inp, out):
        x, y = self._xy(inp, (640, 400))
        amount = max(0, min(int(inp.get("scroll_amount", 3)), 100))  # wheel notches
        dx, dy = {
            "up": (0, -amount), "down": (0, amount),
            "left": (-amount, 0), "right": (amount, 0),
        }.get(inp.get("scroll_direction", "down"), (0, amount))
        self.d.scroll(x, y, dx, dy)

    def _do_type(self, inp, out):
        text = inp.get("text", "")
        denied = self._gate_keyboard(out, f"<{len(text)} chars, sensitive window>")
        if denied:
            return denied
        self.d.type_text(text)

    def _do_key(self, inp, out):
        denied = self._gate_keyboard(out, "<key, sensitive window>")
        if denied:
            return denied
        self.d.key(inp.get("text", ""), repeat=max(1, min(int(inp.get("repeat", 1)), 100)))

    def _do_hold_key(self, inp, out):
        denied = self._gate_keyboard(out, "<key, sensitive window>")
        if denied:
            return denied
        self.d.hold_key(inp.get("text", ""), float(inp.get("duration", 1)))

    def _do_wait(self, inp, out):
        self.d.wait(float(inp.get("duration", 1)))


class DesktopClient:
    """Gives the unchanged agent loop the desktop tools and system prompt.

    The loop is written for the browser, so each request is adjusted here: the tool
    list and prompt are replaced, and `toolset_name` is removed from results of the
    custom launch tool (only toolset members may carry it).
    """

    def __init__(self, client, desktop_apps=()):
        self._client = client
        self._system = DESKTOP_SYSTEM_PROMPT.format(apps=", ".join(desktop_apps) or "none")
        self.messages = self

    def create(self, **kwargs):
        launch_ids = set()
        messages = []
        for message in kwargs["messages"]:
            content = message["content"]
            if message["role"] == "assistant":
                launch_ids.update(
                    b.id for b in content
                    if getattr(b, "type", None) == "tool_use" and b.name == "launch")
            else:
                content = [
                    {k: v for k, v in b.items() if k != "toolset_name"}
                    if b.get("tool_use_id") in launch_ids else b
                    for b in content
                ]
            messages.append({**message, "content": content})
        kwargs.update(messages=messages, tools=DESKTOP_TOOLS, system=self._system)
        return self._client.messages.create(**kwargs)
