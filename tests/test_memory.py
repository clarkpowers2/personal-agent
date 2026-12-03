"""Memory: the store, the commands, what is refused, and what never reaches a log."""
import builtins
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from src import cli, memory, telegram
from src.config import Config
from src.memory import MemoryRefused, MemoryStore
from src.sensitive import find_secret
from src.tasks import TaskStore
from src.worker import StopFlag, run_queued_task

from .test_telegram import OWNER, STRANGER, FakeAPI, config, message
from .test_worker_mock import FakeBrowser, ScriptedClient, say, use

NOTE = "My home airport is Zanzibar International"
OTHER = "I prefer aisle seats"


@pytest.fixture
def cfg(tmp_path):
    return config(tmp_path)


@pytest.fixture
def parts(cfg):
    api = FakeAPI()
    bot = telegram.Bot(cfg, TaskStore(cfg.workspace_dir), api, OWNER)
    return api, bot, bot.memory


def send(bot, text, **kw):
    bot.handle_update(message(text, **kw))


def press(bot, api, label, card=None, sender=OWNER):
    card = card or [m for m in api.sent if m.buttons][-1]
    data = next(b["callback_data"] for b in card.buttons if b["text"] == label)
    bot.handle_update({"update_id": 7, "callback_query": {
        "id": "cb", "data": data, "from": {"id": sender},
        "message": {"message_id": 3, "date": int(time.time()),
                    "chat": {"id": sender, "type": "private"}}}})


def texts(store):
    return [r["text"] for r in store.list()]


def logged(cfg):
    return "".join(p.read_text() for p in cfg.log_dir.rglob("*") if p.is_file())


# --- the store ----------------------------------------------------------------------
def test_save_list_edit_forget_clear(cfg):
    store = MemoryStore(cfg)
    first = store.add(NOTE, "telegram")
    second = store.add("  two\nlines  ", "cli")
    row = store.get(first)
    assert (row["text"], row["source"], row["pinned"]) == (NOTE, "telegram", 0)
    assert row["created_at"] and texts(store) == [NOTE, "two lines"]
    assert store.edit(second, OTHER) and texts(store) == [NOTE, OTHER]
    assert store.forget(first) and not store.forget(first)
    assert store.add("third", "cli") > second  # numbers are not reused
    assert store.clear() == 2 and store.list() == []
    assert store.add("fourth", "cli") > second + 1


def test_the_table_is_in_the_task_database(cfg):
    MemoryStore(cfg).add(NOTE, "cli")
    TaskStore(cfg.workspace_dir)
    with sqlite3.connect(cfg.workspace_dir / "tasks.db") as c:
        assert c.execute("SELECT COUNT(*) FROM memory").fetchone()[0] == 1


@pytest.mark.parametrize("text", ["", "   ", "x" * 501])
def test_empty_or_long_text_is_refused(cfg, text):
    with pytest.raises(MemoryRefused):
        MemoryStore(cfg).add(text, "cli")


# --- secrets ------------------------------------------------------------------------
SECRETS = {
    "password stated": "my wifi password is bluehorse",
    "password label": "Netflix passwd: hunter2",
    "password unlabelled": "Tr0ub4dor&3x",
    "pin": "bank card PIN is 4821",
    "password in url": "ftp://sam:bluehorse@files.example.com",
    "anthropic key": "sk-ant-api03-AbCdEf123456789",
    "stripe key": "sk_live_51HabcDEF234567",
    "aws key": "AKIAIOSFODNN7EXAMPLE",
    "api key words": "the API key is in the drawer: zzz",
    "random key": "use 9f8a7b6c5d4e3f2a1b0c9d8e7f6a",
    "github token": "ghp_abcdefghijklmnop1234",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abc",
    "bot token": "987654321:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ",
    "token words": "token: abc123",
    "bearer": "Bearer abcdefghijklmnop",
    "card plain": "4111111111111111",
    "card spaced": "visa 4111 1111 1111 1111",
    "card dashed": "5500-0000-0000-0004",
    "card amex": "3782 822463 10005",
    "card full width": "４１１１１１１１１１１１１１１１",
    "card invisible": "4111\u200b1111\u200b1111\u200b1111",
    "bank account": "account number 12345678",
    "routing": "routing: 021000021",
    "iban": "GB29 NWBK 6016 1331 9268 19",
    "unlabelled digits": "send it to 000123456789",
    "ssn dashed": "123-45-6789",
    "ssn spaced": "mine is 123 45 6789",
    "ssn words": "SSN ends in 6789",
}


@pytest.mark.parametrize("text", SECRETS.values(), ids=SECRETS.keys())
def test_secret_looking_text_is_refused_everywhere(cfg, parts, text, capsys):
    api, bot, store = parts
    with pytest.raises(MemoryRefused) as refused:
        store.add(text, "cli")
    assert text not in str(refused.value)
    safe = store.add(OTHER, "cli")
    with pytest.raises(MemoryRefused):
        store.edit(safe, text)
    send(bot, f"/remember {text}")
    send(bot, f"/memory edit {safe} {text}")
    assert texts(store) == [OTHER]
    assert all(m.text.startswith("Not saved") and text not in m.text for m in api.sent)
    out = capsys.readouterr()
    assert text not in out.out + out.err + logged(cfg)


@pytest.mark.parametrize("own", ["sk-test-1234567890", "123456789:AAH-secret_bot_token_value"])
def test_the_agents_own_keys_are_refused(cfg, own):
    with pytest.raises(MemoryRefused):
        MemoryStore(cfg).add(f"remember {own}", "cli")


@pytest.mark.parametrize("text", [
    NOTE, OTHER, "Meetings are on 2026-12-03 and 2026-12-10", "Call me on 555-123-4567",
    "My email is Sam.Lee2@Example.com", "I live at 1200 Main Street, ZIP 30301-1234",
    "Docs are at https://example.com/guides/getting-started-with-version-2",
    "I like the Account page in dark mode", "Flight UA1234 leaves at 6:45",
])
def test_ordinary_facts_are_accepted(text):
    assert find_secret(text) is None


# --- Telegram -----------------------------------------------------------------------
def test_remember_and_list(parts):
    api, bot, store = parts
    send(bot, "/memory")
    send(bot, f"/remember {NOTE}")
    send(bot, f"/remember\n{OTHER}")
    send(bot, "/memory")
    assert "Nothing is saved" in api.sent[0].text
    assert api.sent[1].text == "Saved as item 1."
    assert api.sent[-1].text == f"1. {NOTE}\n2. {OTHER}"
    assert [r["source"] for r in store.list()] == ["telegram", "telegram"]
    assert bot.store.list() == []  # none of these became a task


def test_long_lists_are_split(parts):
    api, bot, store = parts
    for i in range(20):
        store.add(f"item {i} " + "word " * 90, "cli")
    send(bot, "/memory")
    assert len(api.sent) > 1 and all(len(m.text) <= telegram.CARD_LIMIT for m in api.sent)
    assert sum(len(m.text.splitlines()) for m in api.sent) == 20


def test_a_plain_message_is_a_task_and_saves_nothing(parts):
    api, bot, store = parts
    send(bot, "remember that I like tea")
    assert store.list() == [] and len(bot.store.list()) == 1


def test_strangers_cannot_read_or_write(parts):
    api, bot, store = parts
    store.add(NOTE, "cli")
    for command in ("/memory", "/remember x", "/forget 1", "/memory clear"):
        send(bot, command, chat=STRANGER)
    assert api.sent == [] and texts(store) == [NOTE]


@pytest.mark.parametrize("command, yes", [("/forget 1", "Forget"),
                                          ("/memory clear", "Delete all")])
def test_deleting_needs_the_card_and_cancel_comes_first(parts, command, yes):
    api, bot, store = parts
    store.add(NOTE, "cli")
    send(bot, command)
    card = api.sent[-1]
    assert [b["text"] for b in card.buttons] == ["Cancel", yes]
    assert NOTE not in card.text + json.dumps(card.buttons)
    assert texts(store) == [NOTE]  # the command alone deletes nothing
    press(bot, api, "Cancel", card)
    press(bot, api, yes, card)  # the card is used up
    assert texts(store) == [NOTE] and api.answers[-1][1] == "No longer valid."
    send(bot, command)
    press(bot, api, yes, sender=STRANGER)
    assert texts(store) == [NOTE]
    press(bot, api, yes)
    assert store.list() == []


def test_forget_deletes_only_that_item(parts):
    api, bot, store = parts
    store.add(NOTE, "cli")
    store.add(OTHER, "cli")
    send(bot, "/forget 1")
    assert "item 1" in api.sent[-1].text
    press(bot, api, "Forget")
    assert texts(store) == [OTHER]


def test_clear_spares_items_saved_after_the_card(parts):
    api, bot, store = parts
    store.add(NOTE, "cli")
    send(bot, "/memory clear")
    store.add(OTHER, "cli")
    press(bot, api, "Delete all")
    assert texts(store) == [OTHER]


def test_an_old_card_does_nothing(cfg):
    api, now = FakeAPI(), [time.time()]
    bot = telegram.Bot(cfg, TaskStore(cfg.workspace_dir), api, OWNER, clock=lambda: now[0])
    bot.memory.add(NOTE, "cli")
    send(bot, "/forget 1")
    now[0] += cfg.approval_timeout + 1
    press(bot, api, "Forget")
    assert texts(bot.memory) == [NOTE]


@pytest.mark.parametrize("command", ["/forget", "/forget x", "/forget 99", "/remember",
                                     "/memory wipe", "/memory clear now", "/memory edit 1"])
def test_bad_commands_change_nothing(parts, command):
    api, bot, store = parts
    store.add(NOTE, "cli")
    send(bot, command)
    assert texts(store) == [NOTE] and not api.sent[-1].buttons


# --- CLI ----------------------------------------------------------------------------
@pytest.fixture
def at_cli(cfg, monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda **kw: cfg)
    return MemoryStore(cfg)


def test_cli_add_list_edit(at_cli, capsys):
    assert cli.main(["memory", "add", "I", "prefer", "aisle", "seats"]) == 0
    assert cli.main(["memory", "edit", "1", NOTE]) == 0
    assert cli.main(["memory", "list"]) == 0
    assert NOTE in capsys.readouterr().out
    assert at_cli.list()[0]["source"] == "cli"
    assert cli.main(["memory", "add", "4111 1111 1111 1111"]) == 1
    assert "4111" not in capsys.readouterr().err and texts(at_cli) == [NOTE]


@pytest.mark.parametrize("argv", [["memory", "forget", "1"], ["memory", "clear"]])
def test_cli_deleting_needs_yes(at_cli, monkeypatch, argv, capsys):
    at_cli.add(NOTE, "cli")
    for answer in ("", "n", "no"):
        monkeypatch.setattr(builtins, "input", lambda q: answer)
        assert cli.main(argv) == 1

    def closed(question):
        raise EOFError

    monkeypatch.setattr(builtins, "input", closed)
    assert cli.main(argv) == 1 and texts(at_cli) == [NOTE]
    asked = []
    monkeypatch.setattr(builtins, "input", lambda q: asked.append(q) or "y")
    assert cli.main(argv) == 0 and at_cli.list() == []
    assert NOTE not in asked[0]


# --- recall -------------------------------------------------------------------------
class Spy(ScriptedClient):
    def create(self, **kw):
        self.system = kw["system"]
        return super().create(**kw)


def run(cfg, responses, prompt="do it"):
    store, stop = TaskStore(cfg.workspace_dir), StopFlag()
    task_id = store.create(prompt, status="queued")
    client = Spy(stop, responses)
    browser = FakeBrowser(stop)
    run_queued_task(store.claim_next_task(), cfg, client, store, stop,
                    browser_factory=lambda c, a: browser)
    return store.get(task_id), client


def test_recall_gives_the_model_the_newest_50(cfg):
    store = MemoryStore(cfg)
    for i in range(1, 56):
        store.add(f"fact-{i}.", "cli")
    _, client = run(cfg, [say("ok")])
    lines = client.system.splitlines()
    assert [x for x in lines if "fact-" in x] == [f"{i}. fact-{i}." for i in range(6, 56)]
    assert '"event": "memory_recall", "count": 50' in logged(cfg)
    assert "fact-" not in logged(cfg)


def test_no_items_leaves_the_prompt_alone(cfg):
    _, client = run(cfg, [say("ok")])
    assert memory.CONTEXT_HEAD not in client.system


def test_recall_also_reaches_a_task_with_skills(cfg):
    folder = cfg.skills_dir / "one"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: one\ndescription: d\n---\nbody\n")
    MemoryStore(cfg).add(NOTE, "cli")
    _, client = run(cfg, [say("ok")])
    assert NOTE in client.system and "load_skill" in client.system


# --- logs and approval cards --------------------------------------------------------
def test_memory_text_never_reaches_a_log(cfg, capsys):
    store = MemoryStore(cfg)
    item = store.add(NOTE, "cli")
    store.edit(item, NOTE + " now")
    store.edit(item, NOTE)
    task, _ = run(cfg, [use("type", {"text": NOTE}), say(f"You said: {NOTE.upper()}")],
                  prompt=f"check that {NOTE}")
    store.forget(item)
    out = capsys.readouterr()
    everything = (logged(cfg) + out.out + out.err).lower()
    assert "zanzibar" not in everything and "[memory item 1]" in everything
    actions = [json.loads(x) for x in (cfg.log_dir / memory.LOG_FILE).read_text().splitlines()]
    assert [(a["action"], a["id"]) for a in actions] == [
        ("save", 1), ("edit", 1), ("edit", 1), ("forget", 1)]
    assert all(set(a) == {"ts", "action", "id"} for a in actions)


@pytest.mark.parametrize("url", [
    "https://other.test/?q=My%20home%20airport%20is%20Zanzibar%20International",
    "https://other.test/?q=My+home+airport+is+Zanzibar+International",
])
def test_approval_text_shows_only_the_item_number(cfg, url):
    MemoryStore(cfg).add(NOTE, "cli")
    r = memory.recall(cfg)
    from src.worker import DenyApprovals

    approvals = DenyApprovals()
    approvals.hide = r.cfg.hide_memory
    approvals.check_payment_submit("x" * 120 + " " + NOTE)  # would be cut at 160 characters
    approvals.confirm(f"Open {url}")
    approvals.check_connector_write("notes.add", json.dumps({"body": NOTE}))
    shown = approvals.summary()
    assert "Zanzibar" not in shown and "My home" not in shown
    assert shown.count("[memory item 1]") >= 2


def test_waiting_approval_card_shows_only_the_item_number(tmp_path):
    cfg = config(tmp_path, approval_mode="telegram", approval_timeout=0.2)
    MemoryStore(cfg).add(NOTE, "cli")
    telegram.heartbeat_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    telegram.heartbeat_path(cfg).touch()
    store, stop = TaskStore(cfg.workspace_dir), StopFlag()
    task_id = store.create("do it", status="queued")

    class Form(FakeBrowser):
        def active_is_password(self):
            return False

        def focused_form_summary(self):
            return f"checkout payment {NOTE}"

    browser = Form(stop)
    client = ScriptedClient(stop, [use("type", {"text": "x\n"})])
    run_queued_task(store.claim_next_task(), cfg, client, store, stop,
                    browser_factory=lambda c, a: browser)
    row = store.get(task_id)
    assert "[memory item 1]" in row["approval_action"]
    assert "Zanzibar" not in row["approval_action"] + row["result"] + logged(cfg)


def test_the_model_has_no_way_to_save(cfg):
    task, _ = run(cfg, [use("remember", {"text": NOTE}), say("done")])
    assert MemoryStore(cfg).list() == []
