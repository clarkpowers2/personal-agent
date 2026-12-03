"""Telegram channel with a mocked Bot API: no network, no real model."""
import json
import logging
import re
import stat
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from src import cli, telegram
from src.config import Config, ConfigError, load_config
from src.console_approvals import POLL_SECONDS  # noqa: F401  (shared waiting mechanism)
from src.tasks import TaskStore
from src.worker import StopFlag, run_queued_task

BOT_TOKEN = "123456789:AAH-secret_bot_token_value-xyz0123456789"
OWNER = 5550001
STRANGER = 5559999
PNG = b"\x89PNG\r\n\x1a\nfake"
SECRET_TEXT = "dummy-password-42"


def config(tmp_path, **settings):
    return Config(api_key="sk-test-1234567890", telegram_token=BOT_TOKEN, max_steps=5,
                  workspace_dir=tmp_path / "ws", log_dir=tmp_path / "logs",
                  state_dir=tmp_path / "state", skills_dir=tmp_path / "skills", **settings)


class FakeAPI:
    """Stands in for TelegramAPI: records what the bot sends."""

    def __init__(self):
        self.sent, self.photos, self.answers, self.updates = [], [], [], []
        self.offsets = []  # (there is deliberately no edit_message: cards are never edited)

    def get_updates(self, offset, timeout=30):
        self.offsets.append(offset)
        batch = [u for u in self.updates if offset is None or u["update_id"] >= offset]
        self.updates = [u for u in self.updates if u not in batch]
        if not batch:
            time.sleep(0.01)
        return batch

    def send_message(self, chat_id, text, buttons=None):
        self.sent.append(SimpleNamespace(chat_id=chat_id, text=text, buttons=buttons or []))
        return len(self.sent)

    def send_photo(self, chat_id, path, caption=""):
        self.photos.append((chat_id, path.name, path.read_bytes()))

    def answer_callback(self, callback_id, text=""):
        self.answers.append((callback_id, text))


def message(text, chat=OWNER, sender=None, kind="private", date=None):
    return {"update_id": 1, "message": {
        "message_id": 1, "date": int(time.time()) if date is None else date, "text": text,
        "chat": {"id": chat, "type": kind}, "from": {"id": chat if sender is None else sender}}}


@pytest.fixture
def cfg(tmp_path):
    return config(tmp_path, approval_mode="telegram", approval_timeout=20)


@pytest.fixture
def parts(cfg):
    api, store = FakeAPI(), TaskStore(cfg.workspace_dir)
    return api, store, telegram.Bot(cfg, store, api, OWNER)


# --- access control -----------------------------------------------------------------
@pytest.mark.parametrize("update", [
    message("/task do it", chat=STRANGER),
    message("plain text", chat=STRANGER),
    message("/tasks", chat=STRANGER),
    message("/task do it", chat=-100123, sender=OWNER, kind="group"),
    message("/task do it", chat=-100123, sender=OWNER, kind="supergroup"),
    message("/task do it", chat=OWNER, sender=STRANGER),  # someone else inside the owner's chat
    message("/task do it", chat=OWNER, kind="channel"),
])
def test_messages_from_other_chats_get_no_reply_and_are_not_processed(parts, update, capsys):
    api, store, bot = parts
    bot.handle_update(update)
    assert api.sent == [] and api.photos == [] and store.list() == []
    out = capsys.readouterr()
    assert "do it" not in out.out + out.err and "plain text" not in out.out + out.err


def test_callbacks_from_other_chats_are_ignored(parts):
    api, store, bot = parts
    task_id = store.create("x", status="queued")
    bot.handle_update({"update_id": 2, "callback_query": {
        "id": "c", "from": {"id": STRANGER}, "data": f"a:{task_id}:1:abc",
        "message": {"message_id": 1, "date": int(time.time()),
                    "chat": {"id": STRANGER, "type": "private"}}}})
    assert api.answers == [] and api.sent == []


def test_old_messages_are_ignored(parts):
    api, store, bot = parts
    bot.handle_update(message("/task old", date=int(time.time()) - 301))
    bot.handle_update(message("/task fresh", date=int(time.time()) - 200))
    assert [t["prompt"] for t in store.list()] == ["fresh"]


def test_rate_limit_is_20_commands_a_minute(parts):
    api, store, bot = parts
    for number in range(20):
        bot.handle_update(message(f"/task t{number}"))
    assert len(store.list()) == 20 and all("queued" in m.text for m in api.sent)
    bot.handle_update(message("/task one too many"))
    assert len(store.list()) == 20 and api.sent[-1].text.startswith("Slow down")


# --- commands ---------------------------------------------------------------------------
def test_task_command_and_plain_message_create_browser_tasks(parts):
    api, store, bot = parts
    bot.handle_update(message("/task Open https://example.com"))
    bot.handle_update(message("just a plain message"))
    bot.handle_update(message("/task@MyBot with a suffix"))
    tasks = sorted(store.list(), key=lambda t: t["id"])
    assert [t["prompt"] for t in tasks] == [
        "Open https://example.com", "just a plain message", "with a suffix"]
    assert all(t["status"] == "queued" and t["target"] == "browser"
               and t["origin"] == "telegram" for t in tasks)
    assert [m.text.split()[1] for m in api.sent] == [str(t["id"]) for t in tasks]
    assert api.sent[0].text.startswith(f"Task {tasks[0]['id']} queued")
    assert all(m.chat_id == OWNER for m in api.sent)


def test_status_tasks_stop_and_help(parts):
    api, store, bot = parts
    first = store.create("first prompt", status="queued", origin="telegram")
    second = store.create("second prompt")
    store.finish(second, "done", "line one\nthe last line")
    bot.handle_update(message(f"/status {second}"))
    assert api.sent[-1].text == f"Task {second}: done\nthe last line"
    bot.handle_update(message("/status 999"))
    assert "no task" in api.sent[-1].text
    bot.handle_update(message("/tasks"))
    assert api.sent[-1].text.splitlines() == [f"{second} done: second prompt",
                                             f"{first} queued: first prompt"]
    bot.handle_update(message(f"/stop {first}"))
    assert "not running" in api.sent[-1].text
    store.claim_next_task()
    bot.handle_update(message(f"/stop {first}"))
    assert "will stop" in api.sent[-1].text and store.stop_requested(first)
    bot.handle_update(message("/help"))
    assert all(c in api.sent[-1].text for c in ("/task", "/status", "/tasks", "/stop", "/help"))
    bot.handle_update(message("/frobnicate"))
    assert "Unknown command" in api.sent[-1].text
    bot.handle_update(message("/task"))
    assert api.sent[-1].text.startswith("Usage")


# --- pairing --------------------------------------------------------------------------------
def pairing(cfg, updates, code="123456", wait=0.5):
    api = FakeAPI()
    api.updates = updates
    return api, telegram.pair(cfg, api, code, wait=wait, poll=0)


def numbered(*updates):
    for number, update in enumerate(updates, 100):
        update["update_id"] = number
    return list(updates)


def test_pair_with_a_wrong_code_is_ignored(cfg):
    api, chat = pairing(cfg, numbered(message("/pair 000000"), message("/pair 12345"),
                                      message("/pair"), message("hello"),
                                      message("/pair 123456 extra")))
    assert chat is None and api.sent == [] and telegram.load_owner(cfg) is None
    assert not telegram.owner_path(cfg).exists()


def test_pair_with_the_right_code_saves_only_the_chat_id(cfg):
    api, chat = pairing(cfg, numbered(message("/pair 999999"), message("/pair 123456")))
    assert chat == OWNER and telegram.load_owner(cfg) == OWNER
    path = telegram.owner_path(cfg)
    assert json.loads(path.read_text()) == {"chat_id": OWNER}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(api.sent) == 1 and api.sent[0].text.startswith("Paired")


def test_pair_stops_at_the_first_match(cfg):
    api, chat = pairing(cfg, numbered(message("/pair 123456"),
                                      message("/pair 123456", chat=STRANGER)))
    assert chat == OWNER and telegram.load_owner(cfg) == OWNER


@pytest.mark.parametrize("update", [
    message("/pair 123456", chat=-1001, sender=OWNER, kind="group"),
    message("/pair 123456", date=int(time.time()) - 600),
])
def test_pair_ignores_groups_and_messages_sent_earlier(cfg, update):
    api, chat = pairing(cfg, numbered(update))
    assert chat is None and telegram.load_owner(cfg) is None


def test_pair_stops_listening_to_an_account_that_keeps_guessing(cfg):
    guesses = [message(f"/pair {n:06d}", chat=STRANGER) for n in range(telegram.PAIR_MAX_WRONG)]
    api, chat = pairing(cfg, numbered(*guesses, message("/pair 123456", chat=STRANGER)))
    assert chat is None and telegram.load_owner(cfg) is None


def test_pairing_command_refuses_when_already_paired(cfg, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda **kw: cfg)
    monkeypatch.setattr(telegram, "TelegramAPI", lambda token: pytest.fail("must not call out"))
    telegram.save_owner(cfg, OWNER)
    assert cli.main(["telegram-pair"]) == 1
    assert "Already paired" in capsys.readouterr().err


def test_pairing_command_needs_a_token(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli, "load_config", lambda **kw: Config(state_dir=tmp_path))
    assert cli.main(["telegram-pair"]) == 2
    assert "TELEGRAM_BOT_TOKEN" in capsys.readouterr().err


def test_pairing_command_prints_a_six_digit_code(cfg, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda **kw: cfg)
    seen = {}

    def fake_pair(config, api, code, **kw):
        seen["code"] = code
        telegram.save_owner(config, OWNER)
        return OWNER

    monkeypatch.setattr(telegram, "pair", fake_pair)
    monkeypatch.setattr(telegram, "TelegramAPI", lambda token: FakeAPI())
    assert cli.main(["telegram-pair"]) == 0
    out = capsys.readouterr().out
    assert len(seen["code"]) == 6 and seen["code"].isdigit() and f"/pair {seen['code']}" in out
    assert str(OWNER) not in out and BOT_TOKEN not in out


# --- approvals through the chat, with the worker running a mocked action -------------------------
class FakeBrowser:
    """A page whose focused field is a password field. Typing is the mocked action."""
    cursor = (0, 0)
    url = "http://127.0.0.1/login"

    def __init__(self):
        self.typed = []

    def screenshot(self):
        return PNG

    def active_is_password(self):
        return True

    def type_text(self, text):
        self.typed.append(text)

    def close(self):
        pass


class Run:
    def __init__(self, cfg, store, origin="telegram", heartbeat=True):
        telegram.heartbeat_path(cfg).parent.mkdir(parents=True, exist_ok=True)
        if heartbeat:
            telegram.heartbeat_path(cfg).touch()  # the channel is "running"
        self.cfg, self.store, self.browser, self.requests = cfg, store, FakeBrowser(), []
        self.id = store.create("type it", status="queued", origin=origin)
        task = store.claim_next_task()
        self.stop = StopFlag()

        def create(**kw):
            self.requests.append(kw)
            if len(self.requests) == 1:
                block = SimpleNamespace(type="tool_use", id="a", name="type",
                                        input={"text": SECRET_TEXT}, toolset_name="computer")
                return SimpleNamespace(content=[block], stop_reason="tool_use", usage=None)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="finished")],
                                   stop_reason="end_turn", usage=None)

        client = SimpleNamespace(messages=SimpleNamespace(create=create))
        self.thread = threading.Thread(target=run_queued_task, args=(
            task, cfg, client, store, self.stop), kwargs={
            "browser_factory": lambda c, a: self.browser}, daemon=True)
        self.thread.start()

    def wait_for(self, status):
        for _ in range(500):
            if self.store.get(self.id)["status"] == status:
                return
            time.sleep(0.01)
        raise AssertionError(f"never reached {status}: {self.store.get(self.id)['status']}")

    def done(self):
        self.thread.join(10)
        assert not self.thread.is_alive()
        return self.store.get(self.id)


UPDATES = iter(range(1000, 10**6))


def press(bot, card, label, **override):
    data = next(b["callback_data"] for b in card.buttons if b["text"] == label)
    query = {"id": f"cb-{data}", "from": {"id": OWNER}, "data": data,
             "message": {"message_id": 7, "date": int(time.time()), "text": card.text,
                         "chat": {"id": OWNER, "type": "private"}}}
    query.update(override)
    bot.handle_update({"update_id": next(UPDATES), "callback_query": query})


def allow(bot, api, card):
    """Press Allow, and Confirm too when the card asks for it (the password task does)."""
    before = len(api.sent)
    press(bot, card, "Allow")
    if len(api.sent) > before and api.sent[-1].text.startswith("Confirm allow?"):
        press(bot, api.sent[-1], "Confirm")


def waiting_card(run, api, bot):
    run.wait_for("waiting_approval")
    bot.tick()
    return api.sent[-1]


def test_card_shows_the_action_and_two_buttons(parts, cfg):
    api, store, bot = parts
    run = Run(cfg, store)
    card = waiting_card(run, api, bot)
    assert "PASSWORD" in card.text and "http://127.0.0.1/login" in card.text
    assert SECRET_TEXT not in card.text and run.browser.typed == []
    assert [b["text"] for b in card.buttons] == ["Deny", "Allow"]
    assert all(len(b["callback_data"].encode()) <= 64 for b in card.buttons)
    bot.tick()
    assert len(api.sent) == 1  # the card is sent once
    press(bot, card, "Deny")
    run.done()


def test_allow_lets_the_action_run(parts, cfg):
    api, store, bot = parts
    run = Run(cfg, store)
    card = waiting_card(run, api, bot)
    assert run.browser.typed == []
    allow(bot, api, card)
    task = run.done()
    assert task["status"] == "done" and run.browser.typed == [SECRET_TEXT]
    assert api.answers[-1][1] == "Allowed" and re.fullmatch(
        rf"Task {run.id} allowed at \d\d:\d\d:\d\d", api.sent[-1].text)


def test_deny_stops_the_action(parts, cfg):
    api, store, bot = parts
    run = Run(cfg, store)
    press(bot, waiting_card(run, api, bot), "Deny")
    task = run.done()
    assert task["status"] == "needs_approval" and task["result"].startswith("Denied by owner:")
    assert run.browser.typed == [] and len(run.requests) == 1
    assert re.fullmatch(rf"Task {run.id} denied at \d\d:\d\d:\d\d", api.sent[-1].text)


def test_a_repeated_press_is_ignored(parts, cfg):
    api, store, bot = parts
    run = Run(cfg, store)
    card = waiting_card(run, api, bot)
    press(bot, card, "Deny")
    run.done()
    answers, sent = len(api.answers), len(api.sent)
    press(bot, card, "Allow")  # the same card, the other button
    press(bot, card, "Deny")
    by_label = {b["text"]: "cb-" + b["callback_data"] for b in card.buttons}
    assert api.answers[answers:] == [(by_label["Allow"], "No longer valid."),
                                     (by_label["Deny"], "No longer valid.")]
    assert len(api.sent) == sent  # a repeated press adds no message
    assert store.get(run.id)["status"] == "needs_approval" and run.browser.typed == []


def test_a_stale_or_forged_press_is_ignored(parts, cfg):
    api, store, bot = parts
    run = Run(cfg, store)
    card = waiting_card(run, api, bot)
    task_id, number = run.id, 1
    for data in (f"a:{task_id}:{number}:0000000000000000", f"a:{task_id}:{number + 1}:abc",
                 f"a:{task_id + 1}:{number}:abc", "a:x:y:z", "garbage", "a:1:2:3:4"):
        press(bot, card, "Allow", data=data)
    assert run.browser.typed == [] and store.get(run.id)["status"] == "waiting_approval"
    allow(bot, api, card)  # the genuine one still works afterwards
    assert run.done()["status"] == "done" and run.browser.typed == [SECRET_TEXT]


def test_a_press_after_the_task_stopped_waiting_is_too_late(tmp_path):
    cfg = config(tmp_path, approval_mode="telegram", approval_timeout=0.4)
    api, store = FakeAPI(), TaskStore(cfg.workspace_dir)
    bot = telegram.Bot(cfg, store, api, OWNER)
    run = Run(cfg, store)
    run.wait_for("waiting_approval")
    bot.tick()
    card = api.sent[-1]
    task = run.done()  # 0.4 s without an answer
    assert task["status"] == "needs_approval"
    assert task["result"].startswith("No decision within 0.4 seconds, denied:")
    press(bot, card, "Allow")
    assert run.browser.typed == [] and api.answers[-1][1].startswith("Too late")


def test_timeout_denies_without_any_press(tmp_path):
    cfg = config(tmp_path, approval_mode="telegram", approval_timeout=0.3)
    run = Run(cfg, TaskStore(cfg.workspace_dir))
    task = run.done()
    assert task["status"] == "needs_approval" and run.browser.typed == []


def test_denied_at_once_when_the_channel_is_not_running(tmp_path):
    cfg = config(tmp_path, approval_mode="telegram")  # 600 s timeout: it must not wait
    run = Run(cfg, TaskStore(cfg.workspace_dir), heartbeat=False)
    task = run.done()
    assert task["status"] == "needs_approval" and run.browser.typed == []
    assert task["result"].startswith("Telegram not running, denied automatically:")


def test_telegram_approvals_are_not_answered_by_the_console_heartbeat(tmp_path):
    from src.console_approvals import heartbeat_path as console_heartbeat
    cfg = config(tmp_path, approval_mode="telegram")
    console_heartbeat(cfg.workspace_dir).parent.mkdir(parents=True, exist_ok=True)
    console_heartbeat(cfg.workspace_dir).touch()
    store = TaskStore(cfg.workspace_dir)
    task_id = store.create("x")
    from src.console_approvals import ApprovalWaiter
    waiter = ApprovalWaiter(cfg, store, task_id, lambda: False, channel="Telegram",
                            available=lambda: telegram.channel_is_running(cfg))
    assert waiter.ask("action") == "unavailable"


def test_a_card_too_long_to_show_offers_only_deny(parts, cfg):
    api, store, bot = parts
    task_id = store.create("x")
    store.request_approval(task_id, "send mail: " + "body " * 2000, time.time() + 600)
    bot.tick()
    card = api.sent[-1]
    assert [b["text"] for b in card.buttons] == ["Deny"] and "only Deny" in card.text
    assert len(card.text) < 4096


def test_a_card_shows_every_field_of_the_action(parts, cfg):
    api, store, bot = parts
    task_id = store.create("x")
    action = ('Connector write tool mail.send with arguments {"to": "a@example.com", '
              '"subject": "Hello", "body": "Line one\\nLine two"}')
    store.request_approval(task_id, action, time.time() + 600)
    bot.tick()
    assert action in api.sent[-1].text
    assert [b["text"] for b in api.sent[-1].buttons] == ["Deny", "Allow"]


# --- results ----------------------------------------------------------------------------------------
def finished(store, cfg, result, status="done", shots=("step-000.png", "step-001.png"), **kw):
    task_id = store.create("p", status="running", origin=kw.get("origin", "telegram"))
    folder = store.task_dir(task_id)
    for name in shots:
        (folder / name).write_bytes(PNG + name.encode())
    store.finish(task_id, status, result)
    return task_id


def test_result_and_newest_screenshot_are_sent_once(parts, cfg):
    api, store, bot = parts
    task_id = finished(store, cfg, "All done.")
    bot.tick()
    bot.tick()
    assert [m.text for m in api.sent] == [f"Task {task_id} done:\n\nAll done."]
    assert api.photos == [(OWNER, "step-001.png", PNG + b"step-001.png")]


def test_long_results_are_truncated_to_3500_characters(parts, cfg):
    api, store, bot = parts
    finished(store, cfg, "x" * 9000)
    bot.tick()
    assert "x" * 3500 in api.sent[0].text and "x" * 3501 not in api.sent[0].text
    assert api.sent[0].text.endswith("[truncated]")


def test_screenshots_over_5_mb_are_not_sent(parts, cfg):
    api, store, bot = parts
    task_id = finished(store, cfg, "ok", shots=())
    (store.task_dir(task_id) / "step-000.png").write_bytes(b"0" * telegram.PHOTO_LIMIT)
    bot.tick()
    assert len(api.sent) == 1 and api.photos == []


def test_only_chat_tasks_are_reported_and_each_screenshot_is_sent_once(parts, cfg):
    api, store, bot = parts
    finished(store, cfg, "from the CLI", origin="")
    bot.tick()
    assert api.sent == [] and api.photos == []
    task_id = finished(store, cfg, "chat task")
    store.set_report(task_id, "text", "step-001.png")  # text and this very photo already sent
    bot.tick()
    assert api.photos == [] and store.get(task_id)["tg_progress"] == "done"


def test_a_failed_photo_does_not_resend_the_text(parts, cfg, monkeypatch):
    api, store, bot = parts
    finished(store, cfg, "ok")
    monkeypatch.setattr(api, "send_photo", lambda *a, **k: (_ for _ in ()).throw(
        telegram.TelegramError("sendPhoto refused")))
    bot.tick()
    bot.tick()
    assert len(api.sent) == 1


# --- the token never leaks ----------------------------------------------------------------------------
def transport(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_api_calls_use_long_polling_with_a_stored_offset():
    seen = []

    def handler(request):
        seen.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200, json={"ok": True, "result": []})

    api = telegram.TelegramAPI(BOT_TOKEN, transport(handler))
    api.get_updates(42)
    api.get_updates(None)
    assert seen[0][0].endswith("/getUpdates") and "api.telegram.org" in seen[0][0]
    assert seen[0][1]["timeout"] == 30 and seen[0][1]["offset"] == 42
    assert "offset" not in seen[1][1]


@pytest.mark.parametrize("failure", ["status", "network", "badjson", "refused"])
def test_errors_never_contain_the_token(failure, caplog, capsys):
    def handler(request):
        url = str(request.url)
        if failure == "network":
            raise httpx.ConnectError(f"cannot reach {url}", request=request)
        if failure == "badjson":
            return httpx.Response(502, text=f"bad gateway for {url}")
        if failure == "refused":
            return httpx.Response(401, json={"ok": False, "description":
                                             f"Unauthorized {BOT_TOKEN} at {url}"})
        return httpx.Response(500, json={"ok": False, "description": f"error at {url}"})

    caplog.set_level(logging.DEBUG)
    api = telegram.TelegramAPI(BOT_TOKEN, transport(handler))
    with pytest.raises(telegram.TelegramError) as raised:
        api.send_message(OWNER, "hi")
    telegram.say(f"cannot send: {raised.value}", BOT_TOKEN)
    everything = (str(raised.value) + repr(raised.value) + repr(api) + caplog.text +
                  "".join(capsys.readouterr()))
    assert BOT_TOKEN not in everything and "AAH-secret" not in everything


def test_scrub_removes_token_urls_and_unknown_bot_tokens():
    text = f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates and bot999999:ABCDEFGHIJKLMN-x"
    cleaned = telegram.scrub(text, BOT_TOKEN)
    assert BOT_TOKEN not in cleaned and "ABCDEFGHIJKLMN" not in cleaned


def test_token_is_masked_in_config(cfg):
    assert BOT_TOKEN not in cfg.redact(f"a {BOT_TOKEN} b") and BOT_TOKEN not in repr(cfg)


def test_no_log_line_in_a_full_session_contains_the_token(cfg, tmp_path, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    api, store = FakeAPI(), TaskStore(cfg.workspace_dir)
    telegram.save_owner(cfg, OWNER)
    api.updates = numbered(message("/task hello"), message("/tasks"), message("/help"))
    stop = threading.Event()
    channel = telegram.Channel(cfg, store, api, stop, announce_seconds=0.02, backoff=(0.01, 0.02))
    failures = iter([telegram.TelegramError(telegram.scrub(
        f"getUpdates failed: bot{BOT_TOKEN}/x", BOT_TOKEN))])
    original = api.get_updates

    def flaky(offset, timeout=30):
        error = next(failures, None)
        if error:
            raise error
        return original(offset, timeout)

    api.get_updates = flaky
    channel.start()
    for _ in range(300):
        if len(store.list()) == 1 and len(api.sent) >= 3:
            break
        time.sleep(0.01)
    stop.set()
    for thread in channel.threads:
        thread.join(5)
    output = "".join(capsys.readouterr()) + caplog.text
    assert "cannot poll" in output and BOT_TOKEN not in output and "hello" not in output
    assert len(store.list()) == 1


# --- running in the worker --------------------------------------------------------------------------------
def test_channel_stays_off_without_a_token(tmp_path, capsys):
    cfg = Config(workspace_dir=tmp_path / "ws", state_dir=tmp_path / "state")
    assert telegram.start_channel(cfg, TaskStore(cfg.workspace_dir), threading.Event()) is None
    assert "off: TELEGRAM_BOT_TOKEN is not set" in capsys.readouterr().err
    on = Config(workspace_dir=tmp_path / "ws", approval_mode="telegram")
    telegram.start_channel(on, TaskStore(on.workspace_dir), threading.Event())
    assert "approvals will be denied" in capsys.readouterr().err


def test_channel_waits_for_pairing_then_handles_commands(cfg, capsys):
    api, store = FakeAPI(), TaskStore(cfg.workspace_dir)
    api.updates = numbered(message("/task from chat"))
    stop = threading.Event()
    channel = telegram.Channel(cfg, store, api, stop, announce_seconds=0.02,
                               pair_check_seconds=0.05)
    channel.start()
    time.sleep(0.2)
    assert api.offsets == [] and store.list() == []  # not paired: it does not even poll
    assert "not paired yet" in capsys.readouterr().err
    telegram.save_owner(cfg, OWNER)
    for _ in range(700):
        if store.list():
            break
        time.sleep(0.01)
    stop.set()
    assert [t["prompt"] for t in store.list()] == ["from chat"]
    assert telegram.load_offset(cfg) == 101


def test_channel_marks_itself_healthy_while_polling(cfg):
    telegram.save_owner(cfg, OWNER)
    api, store, stop = FakeAPI(), TaskStore(cfg.workspace_dir), threading.Event()
    channel = telegram.Channel(cfg, store, api, stop, announce_seconds=0.02)
    channel.start()
    for _ in range(300):
        if telegram.channel_is_running(cfg):
            break
        time.sleep(0.01)
    assert telegram.channel_is_running(cfg)
    stop.set()
    for thread in channel.threads:
        thread.join(5)
    assert not telegram.channel_is_running(cfg)  # stopping removes the heartbeat


def test_config_accepts_telegram_mode_and_reads_the_token_from_the_env_file(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "from-the-shell")
    env = tmp_path / "test.env"
    env.write_text("")
    assert load_config(env, require_key=False).telegram_token == ""
    env.write_text(f"APPROVAL_MODE=telegram\nTELEGRAM_BOT_TOKEN={BOT_TOKEN}\n")
    loaded = load_config(env, require_key=False)
    assert (loaded.approval_mode, loaded.telegram_token) == ("telegram", BOT_TOKEN)
    env.write_text("APPROVAL_MODE=sms\n")
    with pytest.raises(ConfigError, match="telegram"):
        load_config(env, require_key=False)
