"""The domain rule asks before the network is touched: look-alike hosts and the chat flow.

Task 28 ("Open https://example.org", example.com allowed) did ask. These tests keep it so.
The real-browser cases are in test_browser_redirect_guard.py.
"""
import threading
import time
from types import SimpleNamespace

import pytest

from src import telegram
from src.approvals import Approvals
from src.tasks import TaskStore
from src.worker import StopFlag, run_queued_task
from tests.test_telegram import OWNER, FakeAPI, config, press, waiting_card


# --- which hosts count as allowed -------------------------------------------------------
@pytest.mark.parametrize("url,asked", [
    ("https://example.com/", False), ("https://EXAMPLE.COM/x", False),
    ("https://www.example.com/", False), ("https://a.b.example.com/", False),
    ("https://example.org/", True), ("https://www.example.org", True),
    ("https://notexample.com/", True), ("https://example.com.evil.org/", True),
    ("https://example.com@evil.org/", True), ("https://evil.org/?u=example.com", True),
    ("https://example.com./", True), ("http://127.0.0.1/", True), ("file:///etc/hostname", True),
    ("ftp://example.org/", True), ("https://example.org:443/", True),
])
def test_which_urls_ask(url, asked):
    questions = []
    approvals = Approvals(("example.com",), ask=lambda q: questions.append(q) or "n")
    assert approvals.check_navigation(url) is (not asked)
    assert bool(questions) is asked


# --- in the chat flow, before anything loads ----------------------------------------------
class PageBrowser:
    """Records goto: the stand-in for the first network contact."""
    cursor = (0, 0)
    url = "about:blank"

    def __init__(self):
        self.visited = []

    def goto(self, url):
        self.visited.append(url)
        self.url = url

    def screenshot(self):
        return b"\x89PNG\r\n\x1a\nfake"

    def close(self):
        pass


class NavigationRun:
    def __init__(self, cfg, store, url="https://example.org"):
        telegram.heartbeat_path(cfg).parent.mkdir(parents=True, exist_ok=True)
        telegram.heartbeat_path(cfg).touch()
        self.store, self.browser, self.requests = store, PageBrowser(), []
        self.id = store.create(f"Open {url}", status="queued", origin="telegram")
        task = store.claim_next_task()

        def create(**kw):
            self.requests.append(kw)
            if len(self.requests) == 1:
                blocks = [SimpleNamespace(type="tool_use", id="a", name="navigate",
                                          input={"url": url}),
                          SimpleNamespace(type="tool_use", id="b", name="screenshot", input={},
                                          toolset_name="computer")]
                return SimpleNamespace(content=blocks, stop_reason="tool_use", usage=None)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="the heading")],
                                   stop_reason="end_turn", usage=None)

        self.thread = threading.Thread(target=run_queued_task, args=(
            task, cfg, SimpleNamespace(messages=SimpleNamespace(create=create)), store,
            StopFlag()), kwargs={"browser_factory": lambda c, a: self.browser}, daemon=True)
        self.thread.start()

    def wait_for(self, status):
        for _ in range(500):
            if self.store.get(self.id)["status"] == status:
                return
            time.sleep(0.01)
        raise AssertionError(self.store.get(self.id)["status"])

    def done(self):
        self.thread.join(10)
        assert not self.thread.is_alive()
        return self.store.get(self.id)


@pytest.fixture
def chat(tmp_path):
    cfg = config(tmp_path, approval_mode="telegram", approval_timeout=20)
    api, store = FakeAPI(), TaskStore(cfg.workspace_dir)
    return cfg, api, store, telegram.Bot(cfg, store, api, OWNER)


def test_unlisted_domain_sends_a_card_before_anything_loads(chat):
    cfg, api, store, bot = chat
    run = NavigationRun(cfg, store)
    card = waiting_card(run, api, bot)
    assert "example.org" in card.text and [b["text"] for b in card.buttons] == ["Deny", "Allow"]
    assert run.browser.visited == []  # nothing has been loaded while the card is open
    press(bot, card, "Deny")
    task = run.done()
    assert task["status"] == "needs_approval" and run.browser.visited == []
    assert task["result"].startswith("Denied by owner: Navigate to a domain not in the allowlist")


def test_allow_loads_the_page_and_the_domain_is_asked_about_once(chat):
    cfg, api, store, bot = chat
    run = NavigationRun(cfg, store)
    press(bot, waiting_card(run, api, bot), "Allow")
    task = run.done()
    assert task["status"] == "done" and run.browser.visited == ["https://example.org"]
    assert len([m for m in api.sent if m.buttons]) == 1


def test_allowed_domain_needs_no_card(chat):
    cfg, api, store, bot = chat
    run = NavigationRun(cfg, store, url="https://www.example.com/page")
    assert run.done()["status"] == "done" and run.browser.visited == ["https://www.example.com/page"]
    bot.tick()
    assert [m for m in api.sent if m.buttons] == []
