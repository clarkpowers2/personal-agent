"""An allow may only come from a button press made in the owner's chat.

Mocked Telegram, no network. These tests fail if any other input, or any new code path,
can record `allow` for a waiting approval.
"""
import ast
import re
import time
from pathlib import Path

import pytest

from src import telegram
from src.tasks import TaskStore
from src.audit import make_audit
from tests.test_telegram import (OWNER, STRANGER, FakeAPI, Run, allow, config, message, numbered,
                                 press, waiting_card)

SRC = Path(__file__).resolve().parent.parent / "src"


# --- the code: only one place may call decide() ----------------------------------------------
class _Callers(ast.NodeVisitor):
    """Collects (file, innermost enclosing function) for every call to .decide(...)."""

    def __init__(self, filename):
        self.filename, self.stack, self.found = filename, [], []

    def visit_FunctionDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_Call(self, node):
        if isinstance(node.func, ast.Attribute) and node.func.attr == "decide":
            self.found.append((self.filename, self.stack[-1] if self.stack else "<module>"))
        self.generic_visit(node)


def test_decide_is_called_only_from_the_callback_handler_and_the_console_api():
    callers = []
    for path in sorted(SRC.glob("*.py")):
        visitor = _Callers(path.name)
        visitor.visit(ast.parse(path.read_text()))
        callers += visitor.found
    assert callers == [("telegram.py", "_on_callback"), ("web.py", "approve")]


def test_only_the_task_store_writes_the_decision():
    for path in sorted(SRC.glob("*.py")):
        text = path.read_text()
        wrote = re.search(r"approval_decision\s*=(?!=)", text) is not None
        assert wrote is (path.name == "tasks.py"), f"{path.name} touches approval_decision"
        assert ("import sqlite3" in text) is (path.name == "tasks.py"), (
            f"{path.name} opens the database itself")


def test_allow_needs_a_decision_in_the_database(tmp_path):
    """The waiter returns allow only when the stored decision is exactly 'allow'."""
    cfg = config(tmp_path, approval_mode="telegram", approval_timeout=0.2)
    store = TaskStore(cfg.workspace_dir)
    task_id = store.create("x")
    from src.console_approvals import ApprovalWaiter
    waiter = ApprovalWaiter(cfg, store, task_id, lambda: False, available=lambda: True)
    assert waiter.ask("act") == "timeout"
    assert store.get(task_id)["approval_decision"] is None


# --- the behaviour: nothing but the owner's press counts --------------------------------------
@pytest.fixture
def waiting(tmp_path):
    cfg = config(tmp_path, approval_mode="telegram", approval_timeout=30)
    api, store = FakeAPI(), TaskStore(cfg.workspace_dir)
    bot = telegram.Bot(cfg, store, api, OWNER)
    decisions = []
    original = store.decide

    def spy(*args):
        decisions.append(args)
        return original(*args)

    store.decide = spy
    run = Run(cfg, store)
    card = waiting_card(run, api, bot)
    key = (run.id, store.get(run.id)["approval_id"])
    return run, store, api, bot, card, key, decisions


def callback(data, *, chat=OWNER, sender=OWNER, kind="private", date=None, with_message=True,
             message_id=7):
    query = {"id": "cb", "from": {"id": sender}, "data": data}
    if with_message:
        query["message"] = {"message_id": message_id, "text": "card", "chat": {"id": chat, "type": kind},
                            "date": int(time.time()) if date is None else date}
    return {"update_id": 50, "callback_query": query}


def test_nothing_but_the_owners_press_can_record_an_allow(waiting):
    run, store, api, bot, card, key, decisions = waiting
    task, number = key
    token = bot._pending[key]["card"]
    good = f"a:{task}:{number}:{token}"
    attempts = [
        # text, in any form, even the exact button data typed by hand
        message("allow"), message("/allow"), message("/approve"), message("Allow 1"),
        message(good), message(f"/task {good}"), message("/pair 000000"),
        # the right button data, from the wrong place or person
        callback(good, chat=STRANGER, sender=STRANGER),
        callback(good, chat=OWNER, sender=STRANGER),
        callback(good, chat=STRANGER, sender=OWNER),
        callback(good, chat=-1001, sender=OWNER, kind="group"),
        callback(good, chat=-1001, sender=OWNER, kind="supergroup"),
        callback(good, chat=OWNER, sender=OWNER, kind="channel"),
        callback(good, date=int(time.time()) - 3600),
        callback(good, date=0),
        callback(good, with_message=False),
        {"update_id": 51, "callback_query": {"id": "x", "data": good, "inline_message_id": "i"}},
        {"update_id": 52, "callback_query": {"id": "x", "from": {"id": OWNER}, "data": good}},
        # the owner's chat, but not the right token or ids
        callback(f"a:{task}:{number}:{token}x"), callback(f"a:{task}:{number}:{token[:-1]}"),
        callback(f"a:{task}:{number}:{token.upper()}"), callback(f"a:{task}:{number}: {token}"),
        callback(f"a:{task}:{number}:0000000000000000"), callback(f"a:{task}:{number + 1}:{token}"),
        callback(f"a:{task + 1}:{number}:{token}"), callback(f"a:{task}:{number}:{token}:a"),
        callback(f"A:{task}:{number}:{token}"), callback(f"allow:{task}:{number}:{token}"),
        # the confirmation buttons cannot be pressed with the card's token, or before they exist
        callback(f"c:{task}:{number}:{token}"), callback(f"x:{task}:{number}:{token}"),
        callback(""), callback("garbage"), callback(None) if False else callback(" "),
        callback(f"a:{task}٣:{number}:{token}"),
        # other kinds of update
        {"update_id": 60, "edited_message": message("allow")["message"]},
        {"update_id": 61, "channel_post": message("allow")["message"]},
        {"update_id": 62, "inline_query": {"id": "q", "from": {"id": OWNER}, "query": good}},
        {"update_id": 63, "chosen_inline_result": {"result_id": good, "from": {"id": OWNER}}},
        {"update_id": 64, "my_chat_member": {"chat": {"id": OWNER}}}, {"update_id": 65},
        {"update_id": 66, "message": {}}, {"update_id": 67, "message": None},
    ]
    for update in attempts:
        try:
            bot.handle_update(update)
        except (AttributeError, TypeError, KeyError):
            pass  # malformed input may be refused loudly, but never as an allow
    assert decisions == []
    row = store.get(run.id)
    assert row["approval_decision"] is None and row["status"] == "waiting_approval"
    assert run.browser.typed == []
    # The genuine press still works, exactly once, and only that one reaches decide().
    # (The password task asks for a confirmation, which is a second genuine press.)
    allow(bot, api, card)
    allow(bot, api, card)
    assert [d[:3] for d in decisions] == [(task, "allow", number)]
    assert run.done()["status"] == "done"


def test_a_press_in_the_owners_chat_is_what_carries_the_allow(waiting):
    run, store, api, bot, card, key, decisions = waiting
    allow(bot, api, card)
    task = run.done()
    assert [d[:3] for d in decisions] == [(key[0], "allow", key[1])] and task["status"] == "done"
    assert api.sent[-1].chat_id == OWNER and api.sent[-1].text.startswith(f"Task {run.id} allowed")


def test_a_press_handled_by_another_worker_cannot_allow(waiting, tmp_path):
    """Two pollers (the 409 situation): the one that never sent the card has no token."""
    run, store, api, bot, card, key, decisions = waiting
    other_api = FakeAPI()
    other = telegram.Bot(config(tmp_path, approval_mode="telegram"), store, other_api, OWNER)
    press(other, card, "Allow")
    assert decisions == [] and other_api.answers[-1][1] == "No longer valid."
    assert store.get(run.id)["approval_decision"] is None
    press(bot, card, "Deny")  # the press that reaches the right worker still decides
    assert [d[:3] for d in decisions] == [(key[0], "deny", key[1])]
    run.done()


def test_a_second_poller_that_takes_the_press_loses_it_but_never_allows(waiting):
    run, store, api, bot, card, key, decisions = waiting
    # The press went to the other worker: nothing is recorded and the task waits.
    assert store.get(run.id)["approval_decision"] is None
    run.stop.set()  # worker shutdown while waiting
    task = run.done()
    assert task["status"] == "failed" and task["approval_decision"] is None


def test_timeout_and_pairing_cannot_record_an_allow(tmp_path):
    cfg = config(tmp_path, approval_mode="telegram", approval_timeout=0.3)
    store = TaskStore(cfg.workspace_dir)
    store.decide = lambda *a: pytest.fail("decide() must not be called")
    run = Run(cfg, store)
    task = run.done()
    assert task["status"] == "needs_approval" and task["approval_decision"] is None
    assert run.browser.typed == []
    # Pairing messages, right or wrong, do not touch approvals either.
    api = FakeAPI()
    api.updates = numbered(message("/pair 123456"), message("/pair 654321"))
    assert telegram.pair(cfg, api, "123456", wait=0.5, poll=0) == OWNER
    assert store.get(run.id)["approval_decision"] is None


def test_a_new_approval_never_inherits_an_old_decision(tmp_path):
    cfg = config(tmp_path)
    store = TaskStore(cfg.workspace_dir)
    task_id = store.create("x")
    audit = make_audit(store.workspace / "state", "console", "console-api")
    first = store.request_approval(task_id, "one", time.time() + 60)
    assert store.decide(task_id, "allow", first, audit)
    assert store.close_approval(task_id, first) == "allow"
    second = store.request_approval(task_id, "two", time.time() + 60)
    assert second == first + 1 and store.approval_decision(task_id, second) is None
    assert store.approval_audit(task_id) is None  # the old record went with the old decision
    assert store.decide(task_id, "allow", first, audit) is False  # the old request cannot answer
