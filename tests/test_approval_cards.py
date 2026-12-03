"""Approval cards: Deny first, a second tap for risky actions, notices, audit, one poller.

Mocked Telegram, no network, no real model. Nothing here talks to the live bot.
"""
import json
import re
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src import telegram
from src.approvals import Approvals
from src.audit import make_audit, salted_hash, valid_audit
from src.tasks import TaskStore
from tests.test_navigation_approval import NavigationRun
from tests.test_telegram import BOT_TOKEN, OWNER, FakeAPI, Run, config, press, waiting_card

ROOT = Path(__file__).resolve().parent.parent
NOTICE = r"Task {id} {word} at \d\d:\d\d:\d\d"


@pytest.fixture
def cfg(tmp_path):
    return config(tmp_path, approval_mode="telegram", approval_timeout=30)


@pytest.fixture
def parts(cfg):
    api, store = FakeAPI(), TaskStore(cfg.workspace_dir)
    return api, store, telegram.Bot(cfg, store, api, OWNER)


def waiting_task(store, action="Connector write tool mail.send with arguments {...}", risky=True,
                 seconds=600):
    task_id = store.create("x")  # running
    number = store.request_approval(task_id, action, time.time() + seconds, risky)
    return task_id, number


def tap(bot, card, label, update_id, message_id=7):
    """Press a button with explicit update and message ids."""
    data = next(b["callback_data"] for b in card.buttons if b["text"] == label)
    bot.handle_update({"update_id": update_id, "callback_query": {
        "id": f"cb{update_id}", "from": {"id": OWNER}, "data": data,
        "message": {"message_id": message_id, "date": int(time.time()), "text": card.text,
                    "chat": {"id": OWNER, "type": "private"}}}})


def row(store, task_id):
    return store.get(task_id)


# --- 1. Deny first --------------------------------------------------------------------------------
@pytest.mark.parametrize("risky", [False, True])
def test_deny_is_the_first_button(parts, risky):
    api, store, bot = parts
    waiting_task(store, risky=risky)
    bot.tick()
    assert [b["text"] for b in api.sent[-1].buttons] == ["Deny", "Allow"]


# --- 2. The second confirmation ------------------------------------------------------------------------
class Recorder(Approvals):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.asked = []

    def confirm(self, reason, risky=False):
        self.asked.append((reason.split(":")[0].split(" with ")[0], risky))
        return False


@pytest.mark.parametrize("call,risky", [
    (lambda a: a.check_password_typing(), True),
    (lambda a: a.check_payment_submit("checkout form"), True),
    (lambda a: a.check_window_typing("My Bank"), True),
    (lambda a: a.check_window_typing("Terminal"), True),
    (lambda a: a.check_launch("gedit"), True),
    (lambda a: a.check_launch("xterm"), True),
    (lambda a: a.check_connector_write("mail.send", "{}"), True),
    (lambda a: a.check_navigation("https://example.org/"), False),  # ordinary navigation
])
def test_which_actions_ask_twice(call, risky):
    approvals = Recorder(("example.com",), desktop_apps=("mousepad",))
    call(approvals)
    assert [flag for _, flag in approvals.asked] == [risky]


def test_actions_that_ask_for_nothing_stay_that_way():
    approvals = Recorder(("example.com",), desktop_apps=("mousepad",))
    assert approvals.check_navigation("https://www.example.com/")
    assert approvals.check_launch("mousepad") and approvals.check_window_typing("Notes")
    assert approvals.asked == []


def test_the_worker_marks_the_action_kind_in_the_task_row(cfg, parts):
    api, store, bot = parts

    def latest_card():
        bot.tick()
        return next(m for m in reversed(api.sent) if m.buttons)

    password = Run(cfg, store)
    password.wait_for("waiting_approval")
    assert row(store, password.id)["approval_risky"] == 1
    press(bot, latest_card(), "Deny")
    password.done()
    navigation = NavigationRun(cfg, store)
    navigation.wait_for("waiting_approval")
    assert row(store, navigation.id)["approval_risky"] == 0
    press(bot, latest_card(), "Deny")
    navigation.done()


def test_first_allow_tap_asks_to_confirm_and_decides_nothing(parts):
    api, store, bot = parts
    task_id, number = waiting_task(store)
    bot.tick()
    card = api.sent[-1]
    tap(bot, card, "Allow", 201)
    assert row(store, task_id)["approval_decision"] is None
    assert row(store, task_id)["status"] == "waiting_approval"
    confirm = api.sent[-1]
    assert confirm.text.startswith("Confirm allow?") and "mail.send" in confirm.text
    assert [b["text"] for b in confirm.buttons] == ["Cancel", "Confirm"]
    assert all(len(b["callback_data"].encode()) <= 64 for b in confirm.buttons)
    tap(bot, card, "Allow", 202)  # tapping Allow again does not stack up confirmations
    assert api.sent[-1] is confirm and api.answers[-1][1].startswith("Confirm or cancel")
    assert row(store, task_id)["approval_decision"] is None


def test_only_confirm_records_allow(parts):
    api, store, bot = parts
    task_id, number = waiting_task(store)
    bot.tick()
    card = api.sent[-1]
    tap(bot, card, "Allow", 301)
    tap(bot, api.sent[-1], "Confirm", 302, message_id=9)
    assert row(store, task_id)["approval_decision"] == "allow"
    assert re.fullmatch(NOTICE.format(id=task_id, word="allowed"), api.sent[-1].text)


def test_cancel_counts_as_deny_and_the_confirmation_is_one_time(parts):
    api, store, bot = parts
    task_id, number = waiting_task(store)
    bot.tick()
    card = api.sent[0]
    tap(bot, card, "Allow", 401)
    confirm = api.sent[-1]
    tap(bot, confirm, "Cancel", 402, message_id=9)
    assert row(store, task_id)["approval_decision"] == "deny"
    assert re.fullmatch(NOTICE.format(id=task_id, word="denied"), api.sent[-1].text)
    sent = len(api.sent)
    tap(bot, confirm, "Confirm", 403, message_id=9)  # too late, and the token is spent
    tap(bot, card, "Allow", 404)
    assert row(store, task_id)["approval_decision"] == "deny" and len(api.sent) == sent
    assert api.answers[-1][1] == "No longer valid."


def test_deny_on_the_card_still_works_once_a_confirmation_is_open(parts):
    api, store, bot = parts
    task_id, number = waiting_task(store)
    bot.tick()
    tap(bot, api.sent[0], "Allow", 501)
    tap(bot, api.sent[0], "Deny", 502)
    assert row(store, task_id)["approval_decision"] == "deny"


def test_the_card_token_cannot_confirm(parts):
    api, store, bot = parts
    task_id, number = waiting_task(store)
    bot.tick()
    token = bot._pending[(task_id, number)]["card"]
    for verb in "cx":
        bot.handle_update({"update_id": 600, "callback_query": {
            "id": "z", "from": {"id": OWNER}, "data": f"{verb}:{task_id}:{number}:{token}",
            "message": {"message_id": 1, "date": int(time.time()),
                        "chat": {"id": OWNER, "type": "private"}}}})
    assert row(store, task_id)["approval_decision"] is None


def test_ordinary_navigation_needs_one_tap_only(parts):
    api, store, bot = parts
    task_id, number = waiting_task(store, "Navigate to a domain not in the allowlist: example.org",
                                   risky=False)
    bot.tick()
    sent = len(api.sent)
    tap(bot, api.sent[-1], "Allow", 701)
    assert row(store, task_id)["approval_decision"] == "allow"
    assert [m.text for m in api.sent[sent:]] == [api.sent[-1].text]  # just the notice
    assert not any(m.text.startswith("Confirm allow?") for m in api.sent)


def test_an_unconfirmed_allow_counts_as_deny_when_time_runs_out(tmp_path):
    cfg = config(tmp_path, approval_mode="telegram", approval_timeout=0.8)
    api, store = FakeAPI(), TaskStore(cfg.workspace_dir)
    bot = telegram.Bot(cfg, store, api, OWNER)
    run = Run(cfg, store)
    card = waiting_card(run, api, bot)
    press(bot, card, "Allow")
    confirm = api.sent[-1]
    assert confirm.text.startswith("Confirm allow?")
    task = run.done()  # nobody confirms
    assert task["status"] == "needs_approval" and run.browser.typed == []
    assert task["result"].startswith("No decision within 0.8 seconds, denied:")
    press(bot, confirm, "Confirm")  # far too late
    assert run.browser.typed == [] and api.answers[-1][1].startswith("Too late")


def test_confirming_a_password_action_runs_it(cfg, parts):
    api, store, bot = parts
    run = Run(cfg, store)
    card = waiting_card(run, api, bot)
    press(bot, card, "Allow")
    assert run.browser.typed == [] and store.get(run.id)["status"] == "waiting_approval"
    press(bot, api.sent[-1], "Confirm")
    assert run.done()["status"] == "done" and run.browser.typed == ["dummy-password-42"]


# --- 3. Notices, and no editing ------------------------------------------------------------------------
def test_the_card_is_never_edited_and_the_notice_is_a_separate_message(parts):
    api, store, bot = parts
    assert not hasattr(telegram.TelegramAPI, "edit_message") and not hasattr(api, "edit_message")
    task_id, number = waiting_task(store, risky=False)
    bot.tick()
    card = api.sent[0]
    text = card.text
    tap(bot, card, "Deny", 801)
    assert card.text == text and len(api.sent) == 2
    assert re.fullmatch(NOTICE.format(id=task_id, word="denied"), api.sent[1].text)
    assert api.sent[1] is not card and api.sent[1].buttons == []


def test_a_card_nobody_answered_gets_a_notice(parts):
    api, store, bot = parts
    task_id, number = waiting_task(store, risky=False)
    bot.tick()
    store.close_approval(task_id, number)  # what the worker does when time runs out
    bot.tick()
    bot.tick()
    notices = [m.text for m in api.sent[1:]]
    assert len(notices) == 1 and re.fullmatch(
        NOTICE.format(id=task_id, word=r"denied \(no answer in time\)"), notices[0])


def test_a_stopped_task_gets_a_stopped_notice(parts):
    api, store, bot = parts
    task_id, number = waiting_task(store, risky=False)
    bot.tick()
    store.request_stop(task_id)
    store.close_approval(task_id, number)
    bot.tick()
    assert re.fullmatch(NOTICE.format(id=task_id, word="stopped"), api.sent[-1].text)


# --- 4. The audit record -------------------------------------------------------------------------------
def test_every_telegram_decision_carries_an_audit_record(cfg, parts):
    api, store, bot = parts
    run = Run(cfg, store)
    card = waiting_card(run, api, bot)
    tap(bot, card, "Allow", 9001, message_id=41)
    tap(bot, api.sent[-1], "Confirm", 9002, message_id=42)
    task = run.done()
    audit = json.loads(task["approval_audit"])
    assert valid_audit(audit)
    assert (audit["source"], audit["update_id"], audit["message_id"]) == ("telegram", 9002, 42)
    assert audit["sender"] == salted_hash(cfg.state_dir, OWNER) and str(OWNER) not in json.dumps(audit)
    assert audit["sender"] != salted_hash(cfg.state_dir, OWNER + 1)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d.*", audit["at"])
    log = [json.loads(line) for line in (cfg.log_dir / f"{run.id}.jsonl").read_text().splitlines()]
    (event,) = [e for e in log if e.get("event") == "approval_allow"]
    assert event["audit"] == audit
    assert not [e for e in log if e.get("event") == "approval_requested" and "audit" in e]


def test_a_deny_is_audited_too(parts):
    api, store, bot = parts
    task_id, number = waiting_task(store, risky=False)
    bot.tick()
    tap(bot, api.sent[0], "Deny", 9100, message_id=51)
    audit = json.loads(row(store, task_id)["approval_audit"])
    assert valid_audit(audit) and (audit["update_id"], audit["message_id"]) == (9100, 51)


def test_the_sender_hash_is_salted_and_the_salt_is_private(cfg):
    one = salted_hash(cfg.state_dir, OWNER)
    assert one == salted_hash(cfg.state_dir, OWNER) and len(one) == 16 and str(OWNER) not in one
    salt = Path(cfg.state_dir) / "audit_salt"
    assert stat.S_IMODE(salt.stat().st_mode) == 0o600
    salt.write_text("00" * 16)
    assert salted_hash(cfg.state_dir, OWNER) != one  # a different salt, a different hash


def test_console_decisions_are_audited_with_their_source(tmp_path):
    from fastapi.testclient import TestClient
    from src.web import create_app
    cfg = config(tmp_path, approval_mode="console", console_token="t" * 20)
    store = TaskStore(cfg.workspace_dir)
    task_id, number = waiting_task(store, risky=False)
    with TestClient(create_app(cfg)) as api:
        response = api.post(f"/api/tasks/{task_id}/approval", json={"decision": "allow"},
                            headers={"Authorization": "Bearer " + "t" * 20})
    assert response.status_code == 200
    audit = json.loads(row(store, task_id)["approval_audit"])
    assert valid_audit(audit) and audit["source"] == "console"
    assert audit["update_id"] is None and audit["message_id"] is None


@pytest.mark.parametrize("bad", [
    None, {}, "text", [],
    {"source": "telegram", "update_id": 1, "message_id": 2, "sender": "0123456789abcdef"},  # no time
    {"source": "telegram", "update_id": None, "message_id": 2, "sender": "0123456789abcdef",
     "at": "2026-12-01T12:00:00+00:00"},
    {"source": "telegram", "update_id": 1, "message_id": None, "sender": "0123456789abcdef",
     "at": "2026-12-01T12:00:00+00:00"},
    {"source": "telegram", "update_id": True, "message_id": 2, "sender": "0123456789abcdef",
     "at": "2026-12-01T12:00:00+00:00"},
    {"source": "telegram", "update_id": 1, "message_id": 2, "sender": "5550001",
     "at": "2026-12-01T12:00:00+00:00"},                       # a raw id is not a hash
    {"source": "telegram", "update_id": 1, "message_id": 2, "sender": "0123456789abcdef",
     "at": "yesterday"},
    {"source": "email", "update_id": None, "message_id": None, "sender": "0123456789abcdef",
     "at": "2026-12-01T12:00:00+00:00"},
    {"source": "console", "update_id": 1, "message_id": None, "sender": "0123456789abcdef",
     "at": "2026-12-01T12:00:00+00:00"},
    {"source": "telegram", "update_id": 1, "message_id": 2, "sender": "0123456789abcdef",
     "at": "2026-12-01T12:00:00+00:00", "extra": 1},
])
def test_a_decision_without_a_complete_record_is_refused(tmp_path, bad):
    store = TaskStore(tmp_path)
    task_id, number = waiting_task(store, risky=False)
    assert not valid_audit(bad)
    assert store.decide(task_id, "allow", number, bad) is False
    assert row(store, task_id)["approval_decision"] is None


def test_an_allow_written_without_a_record_is_treated_as_deny(cfg, parts):
    api, store, bot = parts
    run = Run(cfg, store)
    run.wait_for("waiting_approval")
    with sqlite3.connect(store.path) as c:  # something other than the bot writes the decision
        c.execute("UPDATE tasks SET approval_decision='allow' WHERE id=?", (run.id,))
    task = run.done()
    assert task["status"] == "needs_approval" and run.browser.typed == []
    assert task["result"].startswith("Decision had no audit record, denied:")


def test_an_allow_with_a_forged_record_shape_is_treated_as_deny(cfg, parts):
    api, store, bot = parts
    run = Run(cfg, store)
    run.wait_for("waiting_approval")
    with sqlite3.connect(store.path) as c:
        c.execute("UPDATE tasks SET approval_decision='allow', approval_audit=? WHERE id=?",
                  (json.dumps({"source": "telegram", "update_id": 1, "message_id": None,
                               "sender": "0123456789abcdef", "at": "2026-12-01T12:00:00+00:00"}),
                   run.id))
    task = run.done()
    assert task["status"] == "needs_approval" and run.browser.typed == []


def test_no_audit_is_possible_without_a_salt_directory_so_nothing_is_decided(cfg, parts, monkeypatch):
    api, store, bot = parts
    task_id, number = waiting_task(store, risky=False)
    bot.tick()
    monkeypatch.setattr("src.telegram.make_audit",
                        lambda *a, **k: (_ for _ in ()).throw(PermissionError("read-only")))
    tap(bot, api.sent[0], "Deny", 9200)
    assert row(store, task_id)["approval_decision"] is None  # no record, no decision
    assert api.answers[-1][1].startswith("Could not record")


# --- 5. One poller ---------------------------------------------------------------------------------------
def test_a_second_process_cannot_take_the_polling_lock(cfg):
    first = telegram.acquire_poll_lock(cfg)
    with pytest.raises(telegram.TelegramLocked, match="already polls Telegram") as raised:
        telegram.acquire_poll_lock(cfg)
    assert BOT_TOKEN not in str(raised.value)
    first.close()
    telegram.acquire_poll_lock(cfg).close()  # free again once the holder lets go


def test_starting_the_channel_twice_is_refused_and_a_tokenless_start_takes_no_lock(cfg, tmp_path):
    import threading
    stop = threading.Event()
    store = TaskStore(cfg.workspace_dir)
    channel = telegram.start_channel(cfg, store, stop, api=FakeAPI())
    try:
        with pytest.raises(telegram.TelegramLocked):
            telegram.start_channel(cfg, store, stop, api=FakeAPI())
    finally:
        stop.set()
        for thread in channel.threads:
            thread.join(5)
    off = config(tmp_path / "other")
    off = type(off)(**{**off.__dict__, "telegram_token": ""})
    assert telegram.start_channel(off, TaskStore(off.workspace_dir), threading.Event()) is None
    telegram.acquire_poll_lock(off).close()  # nothing was locked


def test_the_lock_is_released_when_its_holder_dies(cfg):
    holder = subprocess.Popen([sys.executable, "-c", (
        "import sys, time; sys.path.insert(0, %r)\n"
        "from src.config import Config\nfrom src import telegram\n"
        "cfg = Config(state_dir=%r)\n"
        "lock = telegram.acquire_poll_lock(cfg)\nprint('locked', flush=True)\ntime.sleep(60)\n"
    ) % (str(ROOT), str(cfg.state_dir))], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        with pytest.raises(telegram.TelegramLocked, match=f"pid {holder.pid}"):
            telegram.acquire_poll_lock(cfg)
    finally:
        holder.kill()
        holder.wait()
    telegram.acquire_poll_lock(cfg).close()


def test_a_second_worker_exits_with_a_clear_message(cfg):
    first = telegram.acquire_poll_lock(cfg)
    try:
        started = time.monotonic()
        done = subprocess.run([sys.executable, "-c", (
            "import sys; sys.path.insert(0, %r)\n"
            "from src.config import Config\nfrom src.worker import run_worker\n"
            "cfg = Config(api_key='k', telegram_token=%r, state_dir=%r, workspace_dir=%r, "
            "log_dir=%r)\nsys.exit(run_worker(cfg))\n"
        ) % (str(ROOT), BOT_TOKEN, str(cfg.state_dir), str(cfg.workspace_dir), str(cfg.log_dir))],
            capture_output=True, text=True, timeout=60)
    finally:
        first.close()
    assert done.returncode == 3
    assert "another worker already polls Telegram" in done.stderr and "exiting" in done.stderr
    assert BOT_TOKEN not in done.stderr + done.stdout
    assert "worker stopped" not in done.stderr  # it never ran, so it never claimed a task
    assert time.monotonic() - started < 60
