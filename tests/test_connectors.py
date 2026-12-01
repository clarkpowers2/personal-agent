"""Connectors, using only the local fake server. No network, and no write tool is called."""
import builtins
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import cli
from src.approvals import Approvals
from src.config import Config
from src.connectors.registry import ConnectorError, load_registry
from src.extensions import Extensions
from src.tasks import TaskStore
from src.worker import StopFlag, work

ROOT = Path(__file__).resolve().parent.parent
FAKE = ROOT / "tests" / "fake_connector.py"
TOKEN = "tok-SECRET-value-123456"
PNG = b"\x89PNG\r\n\x1a\nfake"
READ = "mcp__mock__read_note"
WRITE = "mcp__mock__write_note"


class FakeBrowser:
    def __init__(self, stop):
        self.stop = stop

    def screenshot(self):
        return PNG

    def close(self):
        self.stop.set()  # one queued task per test


def make_config(tmp_path, *, enabled=True, permission="read_write", env_line=True) -> Config:
    registry = tmp_path / "connectors.toml"
    registry.write_text(f'''
[[connector]]
name = "mock"
transport = "stdio"
command = {sys.executable!r}
args = [{str(FAKE)!r}, {str(tmp_path / "written.txt")!r}]
env = ["EXAMPLE_CONNECTOR_TOKEN"]
permission = "{permission}"
enabled = {"true" if enabled else "false"}
''')
    env = tmp_path / "test.env"
    env.write_text(f"EXAMPLE_CONNECTOR_TOKEN={TOKEN}\n" if env_line else "")
    return Config(api_key="sk-test-1234567890", connectors_file=registry, env_file=env,
                  skills_dir=tmp_path / "skills", workspace_dir=tmp_path / "ws",
                  log_dir=tmp_path / "logs")


def tool_use(name, inp=None):
    block = SimpleNamespace(type="tool_use", id="t1", name=name, input=inp or {})
    return SimpleNamespace(content=[block], stop_reason="tool_use", usage=None)


def say(text):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)],
                           stop_reason="end_turn", usage=None)


def run_worker(cfg, responses, connectors=("mock",)):
    store = TaskStore(cfg.workspace_dir)
    task_id = store.create("x", status="queued", connectors=connectors)
    stop, requests, queue = StopFlag(), [], list(responses)

    def create(**kw):
        requests.append(kw)
        return queue.pop(0)

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    opened = []

    def browser(c, a):
        opened.append(1)
        return FakeBrowser(stop)

    original = store.finish

    def finish(*args):
        original(*args)
        stop.set()  # also ends the loop when a task fails before a browser exists

    store.finish = finish
    work(cfg, client, store, stop, browser_factory=browser)
    return store.get(task_id), requests, opened


@pytest.fixture(autouse=True)
def no_terminal(monkeypatch):
    def fail(*a):
        raise AssertionError("tried to read from the terminal")
    monkeypatch.setattr(builtins, "input", fail)


@pytest.mark.parametrize("settings,names,expected", [
    ({"enabled": False}, ("mock",), "connector mock is not enabled"),
    ({}, ("absent",), "connector absent is not enabled"),
    ({"enabled": False}, ("absent",), "connector absent is not enabled"),
])
def test_disabled_connector_fails_before_the_model(tmp_path, monkeypatch, settings, names, expected):
    monkeypatch.setattr("src.extensions.Connection",
                        lambda *a: pytest.fail("a disabled connector was started"))
    task, requests, opened = run_worker(make_config(tmp_path, **settings), [], names)
    assert task["status"] == "failed" and task["result"] == expected
    assert requests == [] and opened == []


def test_disabled_connector_tools_cannot_be_called(tmp_path):
    cfg = make_config(tmp_path, enabled=False)
    with pytest.raises(ConnectorError, match="connector mock is not enabled"):
        Extensions.open(cfg, Approvals(), ["mock"])
    task, requests, _ = run_worker(cfg, [tool_use(READ), say("done")], connectors=())
    assert requests[0].get("tools") and READ not in [t.get("name") for t in requests[0]["tools"]]


def test_task_without_connectors_is_unchanged(tmp_path):
    from src.computer_tool import TOOLS
    from src.loop import SYSTEM_PROMPT
    _, requests, _ = run_worker(make_config(tmp_path), [say("ok")], connectors=())
    assert requests[0]["tools"] == TOOLS and requests[0]["system"] == SYSTEM_PROMPT


def test_read_tool_runs_without_approval_and_result_is_masked(tmp_path):
    cfg = make_config(tmp_path)
    task, requests, _ = run_worker(
        cfg, [tool_use("mcp__mock__show_environment"), say(f"leak {TOKEN}")])
    assert task["status"] == "done" and task["result"] == "leak ****"
    result = requests[1]["messages"][2]["content"][0]
    assert "toolset_name" not in result
    assert result["content"][0]["text"] == "token=**** anthropic_variables=[]"
    log = (cfg.log_dir / f"{task['id']}.jsonl").read_text()
    assert TOKEN not in log and "token=****" in log


@pytest.mark.parametrize("name", [WRITE, "mcp__mock__unlabelled_tool"])
def test_write_tool_is_denied_in_worker_mode(tmp_path, name):
    cfg = make_config(tmp_path)
    task, requests, _ = run_worker(
        cfg, [tool_use(name, {"text": f"hi {TOKEN}"}), say("must not be requested")])
    assert task["status"] == "needs_approval"
    assert f"Connector write tool mock.{name.split('__')[-1]}" in task["result"]
    assert len(requests) == 1 and not (tmp_path / "written.txt").exists()
    assert TOKEN not in task["result"]
    assert TOKEN not in (cfg.log_dir / f"{task['id']}.jsonl").read_text()


@pytest.mark.parametrize("answer", ["n", ""])
def test_write_tool_denied_at_the_prompt(tmp_path, answer):
    asked = []
    approvals = Approvals(ask=lambda q: asked.append(q) or answer)
    extensions = Extensions.open(make_config(tmp_path), approvals, ["mock"])
    try:
        out = extensions.execute(WRITE, {"text": "x"})
    finally:
        extensions.close()
    assert out.is_error and "NOT performed" in out.text and len(asked) == 1
    assert not (tmp_path / "written.txt").exists()


def test_read_connector_cannot_expose_write_tools(tmp_path):
    asked = []
    approvals = Approvals(ask=lambda q: asked.append(q) or "y")
    extensions = Extensions.open(make_config(tmp_path, permission="read"), approvals, ["mock"])
    try:
        names = {t["name"] for t in extensions.tools}
        assert names == {READ, "mcp__mock__show_environment"}
        assert not extensions.owns(WRITE)
    finally:
        extensions.close()
    task, _, _ = run_worker(make_config(tmp_path, permission="read"),
                            [tool_use(WRITE, {"text": "x"}), say("done")])
    assert task["status"] == "done" and asked == []
    assert not (tmp_path / "written.txt").exists()


def test_missing_variable_is_named_without_values(tmp_path):
    task, requests, opened = run_worker(make_config(tmp_path, env_line=False), [])
    assert task["status"] == "failed" and requests == [] and opened == []
    assert task["result"] == ("connector mock: required variable EXAMPLE_CONNECTOR_TOKEN "
                              "is not set in .env")


def test_variable_is_read_from_env_file_only(tmp_path, monkeypatch):
    monkeypatch.setenv("EXAMPLE_CONNECTOR_TOKEN", "from-the-shell")
    with pytest.raises(ConnectorError, match="EXAMPLE_CONNECTOR_TOKEN"):
        Extensions.open(make_config(tmp_path, env_line=False), Approvals(), ["mock"])


def test_connector_that_cannot_start_fails_before_the_model(tmp_path):
    cfg = make_config(tmp_path)
    cfg.connectors_file.write_text(cfg.connectors_file.read_text().replace(
        repr(sys.executable), "'/no/such/program'"))
    task, requests, _ = run_worker(cfg, [])
    assert task["status"] == "failed" and requests == []
    assert task["result"].startswith("connector mock failed to start:")


def test_defaults_to_disabled_and_example_file_is_valid():
    (entry,) = load_registry(ROOT / "connectors.example.toml").values()
    assert entry.name == "example" and entry.enabled is False and entry.permission == "read"


@pytest.mark.parametrize("text", [
    'env = {TOKEN = "hunter2-secret"}', 'env = ["hunter2 secret"]', 'token = "hunter2-secret"',
    'env = ["ANTHROPIC_API_KEY"]', 'enabled = "true"', 'permission = "hunter2-secret"',
    'env = ["hunter2-secret',
])
def test_bad_entries_are_rejected_without_repeating_values(tmp_path, text):
    base = 'name = "m"\ntransport = "stdio"\ncommand = "x"\n'
    if not text.startswith("permission"):
        base += 'permission = "read"\n'
    path = tmp_path / "connectors.toml"
    path.write_text(f"[[connector]]\n{base}{text}\n")
    with pytest.raises(ConnectorError) as e:
        load_registry(path)
    assert "hunter2" not in str(e.value)


def test_cli_list_starts_nothing(tmp_path, monkeypatch, capsys):
    cfg = make_config(tmp_path, enabled=False)
    monkeypatch.setattr(cli, "load_config", lambda **kw: cfg)
    monkeypatch.setattr("src.connectors.client.Connection.__init__",
                        lambda *a: pytest.fail("list must not start a connector"))
    assert cli.main(["connectors", "list"]) == 0
    assert capsys.readouterr().out.splitlines()[1].split() == ["mock", "disabled", "read_write"]
    assert cli.main(["connectors", "test", "mock"]) == 1


def test_cli_test_lists_categories_and_calls_nothing(tmp_path, monkeypatch, capsys):
    cfg = make_config(tmp_path, permission="read")
    monkeypatch.setattr(cli, "load_config", lambda **kw: cfg)
    monkeypatch.setattr("src.connectors.client.Connection.call",
                        lambda *a: pytest.fail("test must not call a tool"))
    assert cli.main(["connectors", "test", "mock"]) == 0
    rows = {line.split()[0]: line.split()[1] for line in capsys.readouterr().out.splitlines()[1:]}
    assert rows == {"read_note": "read", "show_environment": "read",
                    "write_note": "write", "unlabelled_tool": "write"}


def test_run_stops_connectors_if_the_browser_cannot_start(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda **kw: cfg)
    closed = []
    real_close = Extensions.close

    def close(self):
        closed.append(1)
        real_close(self)

    def broken(*a, **kw):
        raise RuntimeError("no browser")

    monkeypatch.setattr(Extensions, "close", close)
    monkeypatch.setattr("src.browser.Browser.__init__", broken)
    with pytest.raises(RuntimeError, match="no browser"):
        cli.main(["run", "--connector", "mock", "x"])
    assert closed == [1]
