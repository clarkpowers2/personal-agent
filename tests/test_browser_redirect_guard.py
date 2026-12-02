"""Real browser: domain rule on direct, redirected, chained and popup loads; form redirects."""
import gzip
import http.server
import threading
import time

import pytest

from src.approvals import Approvals
from src.browser import Browser
from src.computer_tool import ComputerTool


# --- the real browser: direct, then a redirect, with a request counter on the target -------
class Site:
    """A local server that counts requests. `redirect_to` makes /go answer 302."""

    def __init__(self, redirect_to=None):
        self.hits, self.redirect_to = [], redirect_to
        site = self

        class Handler(http.server.BaseHTTPRequestHandler):
            timeout = 5

            def do_GET(self):
                site.hits.append(self.path)
                if self.path == "/gz":
                    body = gzip.compress(b"<html><body><h1>gzipped heading</h1></body></html>")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Set-Cookie", "seen=1")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if site.redirect_to and self.path == "/go":
                    self.send_response(302)
                    self.send_header("Location", site.redirect_to)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<html><body><h1>landed</h1></body></html>")

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


@pytest.fixture(scope="module")
def sites():
    target = Site()
    entry = Site(redirect_to=f"http://localhost:{target.port}/landed")
    yield entry, target
    entry.close()
    target.close()


class Asker(Approvals):
    """Records each approval reason with how many requests the target server had seen."""

    def __init__(self, allowed, answer, seen=lambda: 0):
        super().__init__(allowed)
        self.answer, self.seen, self.questions = answer, seen, []

    def confirm(self, reason):
        self.questions.append((reason, self.seen()))
        return self.answer == "y"


def real_browser(approvals):
    return Browser("/usr/bin/chromium", nav_guard=approvals.check_navigation)


@pytest.mark.parametrize("answer", ["n", "y"])
def test_direct_navigation_asks_before_the_server_is_contacted(sites, answer):
    entry, target = sites
    target.hits.clear()
    approvals = Asker(("127.0.0.1",), answer, seen=lambda: len(target.hits))
    browser = real_browser(approvals)
    try:
        out = ComputerTool(browser, approvals).execute(
            "navigate", {"url": f"http://localhost:{target.port}/direct"})
    finally:
        browser.close()
    assert len(approvals.questions) == 1 and approvals.questions[0][1] == 0  # nothing seen yet
    assert "localhost" in approvals.questions[0][0]
    assert out.is_error is (answer == "n")
    assert (target.hits == []) if answer == "n" else ("/direct" in target.hits)


@pytest.mark.parametrize("answer", ["n", "y"])
def test_redirect_to_an_unlisted_host_asks_before_it_is_contacted(sites, answer):
    entry, target = sites
    target.hits.clear()
    approvals = Asker(("127.0.0.1",), answer, seen=lambda: len(target.hits))
    browser = real_browser(approvals)
    try:
        ComputerTool(browser, approvals).execute(
            "navigate", {"url": f"http://127.0.0.1:{entry.port}/go"})
    finally:
        browser.close()
    asked = approvals.questions
    assert len(asked) == 1 and "localhost" in asked[0][0] and asked[0][1] == 0
    assert (target.hits == []) if answer == "n" else ("/landed" in target.hits)


def test_every_hop_of_a_redirect_chain_is_checked(sites):
    entry, target = sites
    final = Site()
    middle = Site(redirect_to=f"http://127.0.0.1:{final.port}/end")  # back on an allowed host
    entry.redirect_to = f"http://localhost:{middle.port}/go"          # first hop: not allowed
    approvals = Asker(("127.0.0.1",), "y")
    browser = real_browser(approvals)
    try:
        ComputerTool(browser, approvals).execute(
            "navigate", {"url": f"http://127.0.0.1:{entry.port}/go"})
        assert browser.url == f"http://127.0.0.1:{final.port}/end"
    finally:
        browser.close()
        entry.redirect_to = f"http://localhost:{target.port}/landed"
        middle.close()
        final.close()
    assert len(approvals.questions) == 1 and "localhost" in approvals.questions[0][0]
    assert "/end" in final.hits


def test_a_popup_to_an_unlisted_host_is_asked_about_before_it_loads(sites):
    entry, target = sites
    target.hits.clear()
    approvals = Asker(("127.0.0.1",), "n", seen=lambda: len(target.hits))
    browser = real_browser(approvals)
    try:
        browser.page.goto(f"http://127.0.0.1:{entry.port}/page")
        browser.page.set_content(
            f'<a id=l target=_blank href="http://localhost:{target.port}/popup">open</a>')
        with browser._context.expect_page(timeout=30000):
            browser.page.click("#l")
        time.sleep(0.5)
    finally:
        browser.close()
    asked = approvals.questions
    assert len(asked) == 1 and "localhost" in asked[0][0] and asked[0][1] == 0
    assert target.hits == []  # denied: the popup never reached the server


def test_pages_on_allowed_hosts_still_load_normally(sites):
    entry, target = sites
    approvals = Approvals(("127.0.0.1",), ask=lambda q: pytest.fail("must not ask"))
    browser = real_browser(approvals)
    try:
        browser.page.goto(f"http://127.0.0.1:{entry.port}/gz")  # compressed body, with a cookie
        assert browser.page.inner_text("h1") == "gzipped heading"
        assert any(c["name"] == "seen" for c in browser._context.cookies())
        browser.goto(f"http://127.0.0.1:{entry.port}/page")
        assert browser.page.inner_text("h1") == "landed"
    finally:
        browser.close()


# --- form posts answered with a redirect ------------------------------------------------
class FormSite:
    """/form?to=N posts to /pN, which answers N with a redirect to /sink on `host`."""

    def __init__(self):
        self.requests, self.delay, self.host = [], 0.0, "127.0.0.1"
        site = self

        class Handler(http.server.BaseHTTPRequestHandler):
            timeout = 5

            def page(self, body, status=200, headers=()):
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body.encode())

            def do_GET(self):
                site.requests.append(("GET", self.path, self.headers.get("Cookie")))
                if self.path.startswith("/form"):
                    status = self.path.split("=")[1]
                    return self.page(
                        f'<form method=post action="/p{status}?secret=q1w2">'
                        '<input name=a value=kept autofocus>'
                        '<button style="position:fixed;left:0;top:100px;width:200px;height:80px">'
                        'go</button></form>')
                if self.path == "/get307":
                    return self.page("", 307, [("Location", "/sink")])
                self.page("<h1>sink</h1>")

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
                site.requests.append(("POST", self.path.split("?")[0], body))
                time.sleep(site.delay)
                status = int(self.path[2:5])
                self.page("", status, [
                    ("Location", f"http://{site.host}:{site.port}/sink"),
                    ("Set-Cookie", "session=ok; Path=/")])

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def seen(self):
        return [r for r in self.requests if r[1] != "/favicon.ico"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


@pytest.fixture
def form():
    site = FormSite()
    approvals = Asker(("127.0.0.1",), "n")
    browser = real_browser(approvals)
    try:
        yield site, browser, ComputerTool(browser, approvals), approvals
    finally:
        browser.close()
        site.close()


def submit(tool, how):
    if how == "click":
        return tool.execute("left_click", {"coordinate": [100, 140]})
    return tool.execute("key", {"text": "Return"})


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("how", ["click", "enter"])
def test_a_form_post_redirect_that_would_drop_data_fails_the_step(form, status, how):
    site, browser, tool, _ = form
    assert not tool.execute("navigate", {"url": site.url(f"/form?to={status}")}).is_error
    out = submit(tool, how)
    assert out.is_error
    assert f"HTTP {status} redirect would drop the form data" in out.text
    assert "did not. Do not treat it as submitted." in out.text  # not cut off
    assert "q1w2" not in out.text and "kept" not in out.text
    time.sleep(0.5)
    assert [r[:2] for r in site.seen()] == [("GET", f"/form?to={status}"), ("POST", f"/p{status}")]
    assert browser.url == site.url(f"/form?to={status}")  # no error page, no page request
    assert not tool.execute("screenshot", {}).is_error  # reported once


def test_a_slow_307_is_still_reported_by_the_step_that_submitted(form):
    site, _, tool, _ = form
    site.delay = 2.0
    tool.execute("navigate", {"url": site.url("/form?to=307")})
    out = submit(tool, "click")
    assert out.is_error and "would drop the form data" in out.text


def test_a_307_to_an_unlisted_host_fails_without_contacting_or_asking(form):
    site, _, tool, approvals = form
    site.host = "localhost"
    tool.execute("navigate", {"url": site.url("/form?to=307")})
    out = submit(tool, "click")
    assert out.is_error and f"http://localhost:{site.port} did not" in out.text
    assert approvals.questions == [] and "/sink" not in [r[1] for r in site.seen()]


@pytest.mark.parametrize("status", [302, 303])
def test_a_form_post_with_a_cookie_redirect_still_works(form, status):
    site, browser, tool, _ = form
    tool.execute("navigate", {"url": site.url(f"/form?to={status}")})
    out = submit(tool, "click")
    assert not out.is_error, out.text
    browser._settle()
    assert browser.url == site.url("/sink")
    assert ("GET", "/sink", "session=ok") in site.seen()


def test_a_307_on_an_ordinary_page_load_is_still_followed(form):
    site, browser, tool, _ = form
    out = tool.execute("navigate", {"url": site.url("/get307")})
    assert not out.is_error, out.text
    assert browser.url == site.url("/sink")
