"""Console API: no external network and no real model."""
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src import cli
from src import console_approvals
from src.audit import make_audit
from src.config import Config, ConfigError, load_config
from src.tasks import TaskStore
from src.web import create_app, make_server
from src.worker import StopFlag, run_queued_task

TOKEN = "console-TEST-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PNG = b"\x89PNG\r\n\x1a\nfake"
SECRET_TEXT = "dummy-password-42"


def config(tmp_path, **settings):
    return Config(api_key="sk-test-1234567890", console_token=TOKEN, max_steps=5,
                  workspace_dir=tmp_path / "ws", log_dir=tmp_path / "logs",
                  state_dir=tmp_path / "state", skills_dir=tmp_path / "skills", **settings)


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(console_approvals, "POLL_SECONDS", 0.02)


@pytest.fixture
def cfg(tmp_path):
    return config(tmp_path, approval_mode="console", approval_timeout=20)


@pytest.fixture
def api(cfg):
    with TestClient(create_app(cfg)) as client:  # runs the heartbeat
        yield client


# --- access ------------------------------------------------------------------
ROUTES = [("get", "/api/tasks"), ("post", "/api/tasks"), ("get", "/api/tasks/1"),
          ("get", "/api/tasks/1/screenshots/step-000.png"), ("post", "/api/tasks/1/approval"),
          ("post", "/api/tasks/1/stop"), ("get", "/"), ("get", "/docs"),
          ("get", "/openapi.json"), ("get", "/nothing")]


@pytest.mark.parametrize("method,path", ROUTES)
@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN},
    {"Authorization": f"Basic {TOKEN}"}, {"Authorization": f"Bearer {TOKEN}x"},
])
def test_without_the_right_token_everything_is_401(api, method, path, headers):
    assert api.request(method, path, headers=headers).status_code == 401


def test_token_in_the_url_is_not_accepted(api):
    assert api.get(f"/api/tasks?token={TOKEN}").status_code == 401


def test_correct_token_is_200(api):
    response = api.get("/api/tasks", headers=AUTH)
    assert response.status_code == 200 and response.json() == {"tasks": []}


def test_empty_token_refuses_to_start(tmp_path, monkeypatch, capsys):
    empty = Config(workspace_dir=tmp_path / "ws")
    with pytest.raises(ConfigError, match="CONSOLE_TOKEN"):
        create_app(empty)
    monkeypatch.setattr(cli, "load_config", lambda **kw: empty)
    assert cli.main(["console"]) == 2
    assert "CONSOLE_TOKEN is not set" in capsys.readouterr().err


def test_server_binds_to_loopback_only(tmp_path):
    server = make_server(config(tmp_path), port=0)
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        addresses = [s.getsockname()[0] for listener in server.servers for s in listener.sockets]
        assert addresses == ["127.0.0.1"]
    finally:
        server.should_exit = True
        thread.join(10)


def test_settings_come_from_env_file_with_safe_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("APPROVAL_MODE", "console")
    monkeypatch.setenv("CONSOLE_TOKEN", "from-the-shell")
    env = tmp_path / "test.env"
    env.write_text("")
    loaded = load_config(env, require_key=False)
    assert (loaded.approval_mode, loaded.console_token, loaded.console_port,
            loaded.approval_timeout) == ("auto_deny", "", 8788, 600)
    for bad in ("APPROVAL_MODE=allow", "APPROVAL_MODE=email", "CONSOLE_PORT=0",
                "CONSOLE_PORT=abc"):
        env.write_text(bad + "\n")
        with pytest.raises(ConfigError):
            load_config(env, require_key=False)


def test_token_is_masked(cfg):
    assert TOKEN not in cfg.redact(f"x {TOKEN} y") and TOKEN not in repr(cfg)


# --- tasks and screenshots ----------------------------------------------------
def test_submit_list_and_show(api, cfg):
    first = api.post("/api/tasks", headers=AUTH, json={"prompt": "one"})
    second = api.post("/api/tasks", headers=AUTH, json={"prompt": "two", "connectors": ["mock"]})
    assert first.status_code == 201 and first.json()["status"] == "queued"
    listed = api.get("/api/tasks", headers=AUTH).json()["tasks"]
    assert [t["prompt"] for t in listed] == ["two", "one"]
    shown = api.get(f"/api/tasks/{second.json()['id']}", headers=AUTH).json()
    assert shown["connectors"] == ["mock"] and shown["steps"] == [] and shown["approval"] is None
    assert api.get("/api/tasks/999", headers=AUTH).status_code == 404
    for bad in ({}, {"prompt": ""}, {"prompt": "x", "target": "phone"},
                {"prompt": "x", "connectors": ["../x"]}, {"prompt": "x", "status": "done"}):
        assert api.post("/api/tasks", headers=AUTH, json=bad).status_code == 422


def test_desktop_task_follows_desktop_enabled(api, cfg):
    made = api.post("/api/tasks", headers=AUTH, json={"prompt": "x", "target": "desktop"}).json()
    assert made["status"] == "failed"
    assert TaskStore(cfg.workspace_dir).get(made["id"])["result"] == "desktop disabled"


def test_screenshot_name_pattern_is_strict():
    from src.web import SCREENSHOT_RE
    for name in ("../step-000.png", "..", "../tasks.db", "/etc/passwd", "step-000.png/..",
                 "step-000.png\n", "step-00.png", "STEP-000.png", "step-000.PNG"):
        assert not SCREENSHOT_RE.fullmatch(name), name
    assert SCREENSHOT_RE.fullmatch("step-012.png")


def test_screenshot_route_serves_only_step_files(api, cfg, tmp_path):
    store = TaskStore(cfg.workspace_dir)
    task_id = store.create("x", status="queued")
    folder = store.task_dir(task_id)
    (folder / "step-000.png").write_bytes(PNG)
    (folder / "other.png").write_bytes(PNG)
    (folder / "step-1.png").write_bytes(PNG)
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP SECRET")
    (folder / "step-001.png").symlink_to(outside)
    base = f"/api/tasks/{task_id}/screenshots/"
    good = api.get(base + "step-000.png", headers=AUTH)
    assert good.status_code == 200 and good.content == PNG
    # A literal "../" is collapsed by the HTTP client before it is sent, so the encoded
    # forms below are what actually reach the route.
    for name in ("..%2Ftasks.db", "%2e%2e%2ftasks.db", "..%2F..%2F..%2Fsecret.txt",
                 "%2Fetc%2Fpasswd", "..%2F", "other.png", "step-1.png", "step-0000.png",
                 "step-000.png%00", "sub/step-000.png",
                 "step-%D9%A0%D9%A0%D9%A0.png", "step-001.png", "step-002.png"):
        response = api.get(base + name, headers=AUTH)
        assert response.status_code == 404, name
        assert b"SECRET" not in response.content
    assert api.get("/api/tasks/..%2F1/screenshots/step-000.png", headers=AUTH).status_code != 200


# --- approvals, with a mocked action --------------------------------------------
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
    """A worker running one password task on a thread, like the separate process."""

    def __init__(self, cfg):
        self.cfg, self.browser, self.requests = cfg, FakeBrowser(), []
        self.store = TaskStore(cfg.workspace_dir)
        self.id = self.store.create("type it", status="queued")
        task = self.store.claim_next_task()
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
            task, cfg, client, self.store, self.stop), kwargs={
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

    def log(self):
        return (self.cfg.log_dir / f"{self.id}.jsonl").read_text()


def answer(api, run, decision, **extra):
    return api.post(f"/api/tasks/{run.id}/approval", headers=AUTH,
                    json={"decision": decision, **extra})


def test_allow_lets_the_action_run(api, cfg):
    run = Run(cfg)
    run.wait_for("waiting_approval")
    approval = api.get(f"/api/tasks/{run.id}", headers=AUTH).json()["approval"]
    assert "PASSWORD" in approval["action"] and "127.0.0.1/login" in approval["action"]
    assert SECRET_TEXT not in approval["action"] and run.browser.typed == []
    assert answer(api, run, "maybe").status_code == 422
    assert answer(api, run, "allow", approval_id=approval["id"] + 1).status_code == 409
    assert run.browser.typed == []
    assert answer(api, run, "allow", approval_id=approval["id"]).status_code == 200
    task = run.done()
    assert task["status"] == "done" and run.browser.typed == [SECRET_TEXT]
    assert SECRET_TEXT not in run.log() and "password field" in run.log()
    assert answer(api, run, "allow").status_code == 409  # no longer waiting


def test_deny_stops_the_action(api, cfg):
    run = Run(cfg)
    run.wait_for("waiting_approval")
    assert answer(api, run, "deny").status_code == 200
    task = run.done()
    assert task["status"] == "needs_approval" and task["result"].startswith("Denied by owner:")
    assert run.browser.typed == [] and len(run.requests) == 1


def test_timeout_denies(api, tmp_path):
    cfg = config(tmp_path, approval_mode="console", approval_timeout=0.3)
    run = Run(cfg)
    task = run.done()
    assert task["status"] == "needs_approval"
    assert task["result"].startswith("No decision within 0.3 seconds, denied:")
    assert run.browser.typed == []
    assert answer(api, run, "allow").status_code == 409  # too late


def test_expired_request_rejects_a_late_allow(cfg):
    store = TaskStore(cfg.workspace_dir)
    task_id = store.create("x")
    number = store.request_approval(task_id, "act", time.time() - 1)
    audit = make_audit(cfg.state_dir, "console", "console-api")
    assert store.decide(task_id, "allow", number, audit) is False
    assert store.close_approval(task_id, number) is None


@pytest.mark.parametrize("mode", ["auto_deny", "console"])
def test_denied_at_once_without_console_mode_and_a_running_console(tmp_path, mode):
    cfg = config(tmp_path, approval_mode=mode)  # no console app: no heartbeat
    run = Run(cfg)
    task = run.done()
    assert task["status"] == "needs_approval" and run.browser.typed == []
    assert "waiting" not in run.log() and "approval_requested" not in run.log()
    expected = "Denied automatically (no approval" if mode == "auto_deny" else "Console not running"
    assert task["result"].startswith(expected)


def test_auto_deny_ignores_a_running_console(api, tmp_path):
    run = Run(config(tmp_path, approval_mode="auto_deny"))
    assert run.done()["status"] == "needs_approval" and run.browser.typed == []


def test_owner_stop_while_waiting(api, cfg):
    run = Run(cfg)
    run.wait_for("waiting_approval")
    assert api.post(f"/api/tasks/{run.id}/stop", headers=AUTH).status_code == 200
    task = run.done()
    assert task["status"] == "failed" and task["result"] == "stopped by owner"
    assert run.browser.typed == []
    assert api.post(f"/api/tasks/{run.id}/stop", headers=AUTH).status_code == 409


def test_worker_shutdown_while_waiting_denies(api, cfg):
    run = Run(cfg)
    run.wait_for("waiting_approval")
    run.stop.set()
    task = run.done()
    assert task["status"] == "failed" and task["result"] == "interrupted"
    assert run.browser.typed == []


def test_owner_stop_takes_effect_at_the_next_step(api, tmp_path):
    cfg = config(tmp_path)
    store = TaskStore(cfg.workspace_dir)
    task_id = store.create("x", status="queued")
    calls = []

    def create(**kw):
        calls.append(1)
        assert api.post(f"/api/tasks/{task_id}/stop", headers=AUTH).status_code == 200
        block = SimpleNamespace(type="tool_use", id="a", name="screenshot", input={},
                                toolset_name="computer")
        return SimpleNamespace(content=[block], stop_reason="tool_use", usage=None)

    run_queued_task(store.claim_next_task(), cfg,
                    SimpleNamespace(messages=SimpleNamespace(create=create)), store, StopFlag(),
                    browser_factory=lambda c, a: FakeBrowser())
    task = store.get(task_id)
    assert len(calls) == 1 and (task["status"], task["result"]) == ("failed", "stopped by owner")
    assert (cfg.workspace_dir / "tasks" / str(task_id) / "step-001.png").exists()


def test_queued_task_cannot_be_stopped_or_approved(api):
    task_id = api.post("/api/tasks", headers=AUTH, json={"prompt": "x"}).json()["id"]
    assert api.post(f"/api/tasks/{task_id}/stop", headers=AUTH).status_code == 409
    assert api.post(f"/api/tasks/{task_id}/approval", headers=AUTH,
                    json={"decision": "allow"}).status_code == 409
