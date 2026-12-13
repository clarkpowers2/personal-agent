"""Routines: storage, the Telegram commands, the once-a-day scheduler and approvals."""
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src import console_approvals, routines, telegram, worker
from src.config import Config, ConfigError, load_config
from src.loop import SYSTEM_PROMPT
from src.tasks import RoutineRows, TaskStore
from src.worker import StopFlag, run_queued_task, work
from tests.test_telegram import OWNER, STRANGER, FakeAPI, config, message
from tests.test_worker_mock import FakeBrowser, ScriptedClient, say, use

TEXT = "OPEN-THE-DASHBOARD-MARKER"
UTC = timezone.utc
DAY = datetime(2026, 12, 14, tzinfo=UTC)          # EST: 08:00 local is 13:00 UTC


def at(day_offset=0, hour=13, minute=0, second=0):
    return DAY + timedelta(days=day_offset, hours=hour, minutes=minute, seconds=second)


@pytest.fixture
def cfg(tmp_path):
    return config(tmp_path)


@pytest.fixture
def parts(cfg):
    api, store = FakeAPI(), TaskStore(cfg.workspace_dir)
    return api, store, telegram.Bot(cfg, store, api, OWNER)


def routine_rows(cfg):
    return RoutineRows(cfg.workspace_dir).list()


def tasks(store):
    return sorted(store.list(), key=lambda t: t["id"])


def log_lines(cfg):
    path = cfg.log_dir / routines.LOG_FILE
    return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []


# -- the Telegram commands ------------------------------------------------------------------
def test_add_list_on_off_delete(parts, cfg):
    api, store, bot = parts
    bot.handle_update(message(f"/routine add morning 08:00 {TEXT} and more"))
    assert "Routine 1 saved" in api.sent[-1].text and "America/New_York" in api.sent[-1].text
    assert TEXT not in api.sent[-1].text                      # the text is not echoed back
    bot.handle_update(message("/routine list"))
    assert api.sent[-1].text.startswith("1 on 08:00 morning: ")
    bot.handle_update(message("/routine off 1"))
    assert api.sent[-1].text == "Routine 1 is off." and routine_rows(cfg)[0]["enabled"] == 0
    bot.handle_update(message("/routine list"))
    assert api.sent[-1].text.startswith("1 off 08:00")
    bot.handle_update(message("/routine on 1"))
    assert api.sent[-1].text == "Routine 1 is on." and routine_rows(cfg)[0]["enabled"] == 1
    bot.handle_update(message("/routine delete 1"))
    assert api.sent[-1].text == "Routine 1 deleted." and routine_rows(cfg) == []
    bot.handle_update(message("/routine list"))
    assert api.sent[-1].text.startswith("No routines")
    assert store.list() == []                                 # no command starts a task


def test_the_row_has_the_documented_columns(parts, cfg):
    api, store, bot = parts
    bot.handle_update(message("/routine add a 07:05 do it"))
    row = routine_rows(cfg)[0]
    assert set(row.keys()) == {"id", "name", "time_of_day", "task_text", "enabled",
                               "last_run_date", "created_at"}
    assert (row["name"], row["time_of_day"], row["task_text"], row["enabled"]) == (
        "a", "07:05", "do it", 1)


def test_unknown_ids_and_usage(parts):
    api, store, bot = parts
    for text, expected in [("/routine on 9", "There is no routine 9."),
                           ("/routine off 9", "There is no routine 9."),
                           ("/routine delete 9", "There is no routine 9."),
                           ("/routine on x", "Usage: /routine on <id>"),
                           ("/routine", "Usage: /routine add"),
                           ("/routine add", "Usage: /routine add <name> <HH:MM> <task text>"),
                           ("/routine add a", "Usage: /routine add <name> <HH:MM> <task text>"),
                           ("/routine list extra", "Usage: /routine add")]:
        bot.handle_update(message(text))
        assert api.sent[-1].text.startswith(expected), text


def test_the_limit_is_ten_routines(parts, cfg):
    api, store, bot = parts
    for number in range(10):
        bot.handle_update(message(f"/routine add r{number} 08:00 do {number}"))
    assert len(routine_rows(cfg)) == 10
    bot.handle_update(message("/routine add eleven 09:00 do it"))
    assert "limit" in api.sent[-1].text and len(routine_rows(cfg)) == 10
    bot.handle_update(message("/routine delete 3"))
    bot.handle_update(message("/routine add eleven 09:00 do it"))
    assert "saved" in api.sent[-1].text and len(routine_rows(cfg)) == 10


@pytest.mark.parametrize("at_time", ["25:00", "24:00", "9:00", "0900", "08:60", "8:5", "ab:cd",
                                     "08:00:00", "08.00", "-1:00", "٠٨:٠٠"])
def test_a_bad_time_is_rejected(parts, cfg, at_time):
    api, store, bot = parts
    bot.handle_update(message(f"/routine add a {at_time} do it"))
    assert "HH:MM" in api.sent[-1].text and routine_rows(cfg) == []


@pytest.mark.parametrize("text", ["/routine add a 08:00", "/routine add a 08:00   "])
def test_empty_task_text_is_rejected(parts, cfg, text):
    api, store, bot = parts
    bot.handle_update(message(text))
    assert api.sent[-1].text == "The task text is empty." and routine_rows(cfg) == []


@pytest.mark.parametrize("name", ["a/b", "x" * 31, "naïve", "a;b"])
def test_a_bad_name_is_rejected(parts, cfg, name):
    api, store, bot = parts
    bot.handle_update(message(f"/routine add {name} 08:00 do it"))
    assert "name" in api.sent[-1].text and routine_rows(cfg) == []


def test_overlong_task_text_is_rejected(parts, cfg):
    api, store, bot = parts
    bot.handle_update(message("/routine add a 08:00 " + "x" * 4001))
    assert "too long" in api.sent[-1].text and routine_rows(cfg) == []


COMMANDS = ["/routine add a 08:00 do it", "/routine list", "/routine on 1", "/routine off 1",
            "/routine delete 1", "/routine"]


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("who", ["stranger", "group", "other-sender-in-owner-chat", "channel"])
def test_every_routine_command_is_owner_only(parts, cfg, command, who):
    api, store, bot = parts
    bot.routines.add("keep", "08:00", "original", at())
    update = {
        "stranger": message(command, chat=STRANGER),
        "group": message(command, chat=-100123, sender=OWNER, kind="group"),
        "other-sender-in-owner-chat": message(command, chat=OWNER, sender=STRANGER),
        "channel": message(command, chat=OWNER, kind="channel"),
    }[who]
    before = [dict(r) for r in routine_rows(cfg)]
    bot.handle_update(update)
    assert api.sent == [] and [dict(r) for r in routine_rows(cfg)] == before
    assert store.list() == []


def test_the_owner_can_use_every_command_so_the_check_is_the_only_barrier(parts, cfg):
    api, store, bot = parts
    bot.routines.add("keep", "08:00", "original", at())
    for command in COMMANDS:
        bot.handle_update(message(command))
    assert len(api.sent) == len(COMMANDS)


def test_nothing_in_the_logs_holds_the_name_or_the_text(parts, cfg, capsys):
    api, store, bot = parts
    bot.handle_update(message(f"/routine add secretname 08:00 {TEXT}"))
    bot.handle_update(message("/routine off 1"))
    bot.handle_update(message("/routine on 1"))
    routines.run_due(cfg, store, at())
    bot.handle_update(message("/routine delete 1"))
    logged = (cfg.log_dir / routines.LOG_FILE).read_text()
    out = capsys.readouterr()
    for blob in (logged, out.out, out.err):
        assert TEXT not in blob and "secretname" not in blob
    assert {l["event"] for l in log_lines(cfg)} >= {"add", "off", "on", "delete"}


def test_help_lists_the_commands(parts):
    api, store, bot = parts
    bot.handle_update(message("/help"))
    assert "/routine add" in api.sent[-1].text


# -- the scheduler --------------------------------------------------------------------------
def make(cfg, store, at_time="08:00", now=None, text=TEXT):
    return telegram.RoutineStore(cfg).add("r", at_time, text, now or at(0, 11))  # 06:00 local


def test_it_fires_at_the_set_time_as_an_ordinary_task(cfg):
    store = TaskStore(cfg.workspace_dir)
    make(cfg, store)
    assert routines.run_due(cfg, store, at(0, 12, 59, 59)) == []
    events = routines.run_due(cfg, store, at(0, 13))
    assert [e.kind for e in events] == ["fired"]
    (task,) = tasks(store)
    assert (task["prompt"], task["status"], task["origin"], task["persona"],
            task["target"], task["connectors"]) == (TEXT, "queued", "routine", "", "browser", "[]")
    assert events[0].message() == f"routine 1 started task {task['id']}"


def test_it_fires_once_a_day_not_twice(cfg):
    store = TaskStore(cfg.workspace_dir)
    make(cfg, store)
    for moment in (at(0, 13), at(0, 13, 0, 5), at(0, 13, 14), at(0, 18), at(0, 23, 59, 59)):
        routines.run_due(cfg, store, moment)
    assert len(tasks(store)) == 1
    routines.run_due(cfg, store, at(1, 13))
    assert len(tasks(store)) == 2                              # and again the next day


def test_two_checks_at_the_same_moment_start_one_task(cfg):
    store = TaskStore(cfg.workspace_dir)
    make(cfg, store)
    gate = threading.Barrier(4)

    def check():
        gate.wait()
        routines.run_due(cfg, TaskStore(cfg.workspace_dir), at(0, 13))

    threads = [threading.Thread(target=check) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(tasks(store)) == 1


def test_a_run_more_than_15_minutes_late_is_skipped_and_logged(cfg, capsys):
    store = TaskStore(cfg.workspace_dir)
    make(cfg, store)
    events = routines.run_due(cfg, store, at(0, 13, 16))       # the worker "started" 16 min late
    assert [e.kind for e in events] == ["skipped"]
    assert events[0].message().startswith("routine skipped: worker was not running")
    assert tasks(store) == []
    assert [l["event"] for l in log_lines(cfg)] == ["add", "skipped"]
    routines.run_due(cfg, store, at(0, 20))                    # no catch-up later that day
    assert tasks(store) == [] and [l["event"] for l in log_lines(cfg)].count("skipped") == 1
    routines.run_due(cfg, store, at(1, 13))                    # the next day runs normally
    assert len(tasks(store)) == 1


def test_a_day_with_no_check_at_all_is_logged_once_and_not_run(cfg):
    store = TaskStore(cfg.workspace_dir)
    make(cfg, store)                                           # saved day 0 at 06:00
    events = routines.run_due(cfg, store, at(2, 12))           # worker back on day 2, 07:00
    assert [e.kind for e in events] == ["skipped"] and tasks(store) == []
    events = routines.run_due(cfg, store, at(2, 13))           # today's slot is still honoured
    assert [e.kind for e in events] == ["fired"] and len(tasks(store)) == 1


def test_a_routine_added_after_its_time_waits_for_tomorrow(cfg):
    store = TaskStore(cfg.workspace_dir)
    make(cfg, store, now=at(0, 15))                            # 10:00 local, 08:00 has passed
    assert routines.run_due(cfg, store, at(0, 15, 1)) == []
    assert routines.run_due(cfg, store, at(1, 13))[0].kind == "fired"


def test_a_disabled_routine_does_not_fire_and_does_not_catch_up_when_switched_on(cfg):
    store = TaskStore(cfg.workspace_dir)
    make(cfg, store)
    rs = telegram.RoutineStore(cfg)
    rs.set_enabled(1, False, at(0, 12))
    assert routines.run_due(cfg, store, at(0, 13)) == []
    rs.set_enabled(1, True, at(0, 14))                         # 09:00 local: today's slot is gone
    assert routines.run_due(cfg, store, at(0, 14, 1)) == [] and tasks(store) == []
    assert [e.kind for e in routines.run_due(cfg, store, at(1, 13))] == ["fired"]


def test_deleting_a_routine_stops_it(cfg):
    store = TaskStore(cfg.workspace_dir)
    make(cfg, store)
    telegram.RoutineStore(cfg).delete(1)
    assert routines.run_due(cfg, store, at(0, 13)) == [] and tasks(store) == []


def test_times_use_the_configured_zone(tmp_path):
    tokyo = config(tmp_path, timezone="Asia/Tokyo")            # JST is UTC+9: 08:00 is 23:00Z
    store = TaskStore(tokyo.workspace_dir)
    telegram.RoutineStore(tokyo).add("r", "08:00", "x", at(0, 12))   # 21:00 JST, day 0
    assert routines.run_due(tokyo, store, at(0, 13)) == []     # 22:00 JST: nothing for New York
    assert routines.run_due(tokyo, store, at(0, 22, 59)) == []
    assert [e.kind for e in routines.run_due(tokyo, store, at(0, 23))] == ["fired"]


def test_the_zone_comes_from_config_with_a_default(tmp_path, monkeypatch):
    monkeypatch.delenv("TIMEZONE", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-1234567890")
    absent = tmp_path / "no.env"
    assert load_config(absent).timezone == "America/New_York"
    monkeypatch.setenv("TIMEZONE", "Europe/Paris")
    assert load_config(absent).timezone == "Europe/Paris"
    monkeypatch.setenv("TIMEZONE", "Not/AZone")
    with pytest.raises(ConfigError):
        load_config(absent)


# -- through the worker, with the normal approval gate ----------------------------------------
@pytest.fixture
def fixed_now(monkeypatch):
    monkeypatch.setattr(routines, "_utc_now", lambda: at(0, 13, 1))


def run_through_worker(cfg, responses, text=TEXT):
    store = TaskStore(cfg.workspace_dir)
    make(cfg, store, text=text)
    stop = StopFlag()
    browser, client = FakeBrowser(stop), ScriptedClient(stop, responses)
    client.systems = []
    real = client.create
    client.create = lambda **kw: client.systems.append(kw["system"]) or real(**kw)
    work(cfg, client, store, stop, browser_factory=lambda c, a: browser)
    return store, tasks(store)[0], client, browser


def test_the_worker_poll_starts_a_due_routine_and_runs_it_normally(cfg, fixed_now):
    store, task, client, browser = run_through_worker(cfg, [say("all good")])
    assert task["origin"] == "routine" and task["persona"] == ""
    assert (task["status"], task["result"]) == ("done", "all good")
    assert client.systems == [SYSTEM_PROMPT]                   # no persona, nothing added


def test_a_routine_task_that_needs_approval_gets_the_normal_denial(cfg, fixed_now):
    store, task, client, browser = run_through_worker(
        cfg, [use("type", {"text": "hunter2"}), say("must not be requested")])
    assert task["status"] == "needs_approval" and "PASSWORD" in task["result"]
    assert client.calls == 1 and browser.typed == []


class Stand:
    cursor = (0, 0)
    url = "about:blank"

    def __init__(self, guard):
        self.guard, self.typed, self.visited = guard, [], []

    def screenshot(self):
        return b"\x89PNG\r\n\x1a\nfake"

    def active_is_password(self):
        return True

    def type_text(self, text):
        self.typed.append(text)

    def goto(self, url):
        if not self.guard(url):
            raise RuntimeError("net::ERR_BLOCKED_BY_CLIENT")
        self.visited.append(url)

    def close(self):
        pass


def outcome_of(tmp_path, mode, origin):
    """Run one claimed task that wants to type a password, with nobody answering."""
    cfg = config(tmp_path, approval_mode=mode, approval_timeout=0.3)
    cfg.workspace_dir.mkdir(parents=True, exist_ok=True)
    if mode == "console":
        console_approvals.heartbeat_path(cfg.workspace_dir).touch()
    else:
        telegram.heartbeat_path(cfg).touch()
    store = TaskStore(cfg.workspace_dir)
    if origin == "routine":
        make(cfg, store)
        routines.run_due(cfg, store, at(0, 13))
    else:
        store.create(TEXT, status="queued", origin="telegram")
    task = store.claim_next_task()
    made, calls = [], []

    def create(**kw):
        calls.append(kw)
        if len(calls) == 1:
            block = SimpleNamespace(type="tool_use", id="a", name="type",
                                    input={"text": "hunter2"}, toolset_name="computer")
            return SimpleNamespace(content=[block], stop_reason="tool_use", usage=None)
        return say("finished")

    status = run_queued_task(task, cfg, SimpleNamespace(messages=SimpleNamespace(create=create)),
                             store, StopFlag(),
                             browser_factory=lambda c, a: made.append(Stand(a.check_navigation)) or made[0])
    row = store.get(task["id"])
    log = (cfg.log_dir / f"{task['id']}.jsonl").read_text()
    return (status, row["result"], made[0].typed, len(calls), "approval_requested" in log,
            task["origin"])


@pytest.mark.parametrize("mode", ["console", "telegram"])
def test_an_unanswered_approval_times_out_the_same_for_a_routine_task(tmp_path, mode):
    ordinary = outcome_of(tmp_path / "a", mode, "telegram")
    routine = outcome_of(tmp_path / "b", mode, "routine")
    assert routine[-1] == "routine" and ordinary[-1] == "telegram"
    assert routine[:-1] == ordinary[:-1]
    status, result, typed, calls, asked, _ = routine
    assert status == "needs_approval" and "No decision within 0.3 seconds, denied" in result
    assert typed == [] and calls == 1 and asked


def test_a_broken_routine_check_does_not_stop_the_worker(cfg, monkeypatch, capsys):
    store = TaskStore(cfg.workspace_dir)
    monkeypatch.setattr(routines, "run_due", lambda *a, **k: 1 / 0)
    stop = StopFlag()
    browser = FakeBrowser(stop)
    store.create("normal task", status="queued")
    work(cfg, ScriptedClient(stop, [say("ok")]), store, stop, browser_factory=lambda c, a: browser)
    assert store.get(1)["status"] == "done"
    assert "routine check failed: ZeroDivisionError" in capsys.readouterr().err
