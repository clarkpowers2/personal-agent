import http.server
import threading

import pytest

from src.approvals import Approvals, has_payment_words
from src.browser import Browser
from src.computer_tool import ComputerTool

PAGE = b"""<html><body>
<form action="/done" method="post">
<input id="pw" type="password" name="pw" autofocus>
<input id="u" type="text" name="user">
</form>
<form action="/pay" method="post">
<input id="cc" type="text" name="card_number" placeholder="Card number">
<button id="pay" type="submit">Pay now</button>
</form></body></html>"""


class H(http.server.BaseHTTPRequestHandler):
    # Chromium can open a socket and then sit on it. readline() would pin the
    # one server thread, and HTTPServer.shutdown() would wait on that thread
    # forever (threading.Condition.wait). This is the accepted-socket timeout,
    # so the handler returns and serve_forever can see the shutdown flag.
    timeout = 5

    def do_GET(self):
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
        self.wfile.write(PAGE)
    do_POST = do_GET
    def log_message(self, *a): pass


@pytest.fixture(scope="module")
def server():
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    # Not a daemon: teardown joins this thread after shutdown.
    thread = threading.Thread(target=srv.serve_forever, name="approvals-http")
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}/"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join()


class _Shared:
    """One Chromium for the whole module (launch is slow); approvals swapped per test."""
    approvals = None
    browser = None


class _Proxy:
    def __init__(self):
        self.b = None

    def close(self):  # per-test close is a no-op; module teardown closes for real
        pass

    def __getattr__(self, n):
        return getattr(_Shared.browser, n)


@pytest.fixture(scope="module", autouse=True)
def _browser(server):
    """Launch after the server so teardown closes Chromium before the server joins.

    A live page keeps a socket in the server thread. Closing the browser first
    drops that socket, then server() can shutdown() and join the thread.
    """
    browser = Browser("/usr/bin/chromium",
                      nav_guard=lambda url: _Shared.approvals.check_navigation(url))
    _Shared.browser = browser
    try:
        yield
    finally:
        try:
            browser.close()
        finally:
            pw = getattr(browser, "_pw", None)
            stop = getattr(pw, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    pass
            _Shared.browser = None


def make(answers, allowed=("127.0.0.1",)):
    asked = []
    it = iter(answers)
    def ask(q):
        asked.append(q)
        return next(it)
    a = Approvals(allowed, ask=ask)
    _Shared.approvals = a
    _Shared.browser.page.goto("about:blank")
    b = _Proxy()
    return a, b, ComputerTool(_Shared.browser, a), asked


def test_password_typing_denied_with_n(server):
    a, b, tool, asked = make(["n"])
    try:
        b.goto(server)
        b.page.focus("#pw")
        out = tool.execute("type", {"text": "hunter2"})
        assert out.is_error and "Denied" in out.text
        assert b.page.input_value("#pw") == ""           # nothing typed
        assert "hunter2" not in str(out.logged_input)
        assert len(asked) == 1
    finally:
        b.close()


def test_password_typing_default_deny_on_empty_answer(server):
    a, b, tool, _ = make([""])
    try:
        b.goto(server); b.page.focus("#pw")
        assert tool.execute("type", {"text": "x"}).is_error
        assert b.page.input_value("#pw") == ""
    finally:
        b.close()


def test_password_typing_allowed_with_y(server):
    a, b, tool, _ = make(["y"])
    try:
        b.goto(server); b.page.focus("#pw")
        assert not tool.execute("type", {"text": "abc"}).is_error
        assert b.page.input_value("#pw") == "abc"
    finally:
        b.close()


def test_normal_field_needs_no_approval(server):
    a, b, tool, asked = make([])
    try:
        b.goto(server); b.page.focus("#u")
        assert not tool.execute("type", {"text": "bob"}).is_error
        assert asked == []
    finally:
        b.close()


def test_payment_form_submit_click_denied(server):
    a, b, tool, asked = make(["n"])
    try:
        b.goto(server)
        box = b.page.locator("#pay").bounding_box()
        out = tool.execute("left_click", {"coordinate": [int(box["x"] + 5), int(box["y"] + 5)]})
        assert out.is_error and len(asked) == 1
        assert b.page.url.rstrip("/").endswith(server.rstrip("/").split("/")[-1]) or "/pay" not in b.page.url
    finally:
        b.close()


def test_non_allowlisted_domain_prompts_and_denies(server):
    a, b, tool, asked = make(["n"], allowed=("example.com",))
    try:
        out = tool.execute("navigate", {"url": server})
        assert out.is_error and len(asked) == 1
    finally:
        b.close()


def test_payment_words():
    assert has_payment_words("Enter your credit card number") and has_payment_words("CVV")
    assert not has_payment_words("Search the docs")
