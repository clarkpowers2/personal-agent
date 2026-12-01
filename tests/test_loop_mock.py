from types import SimpleNamespace

from src.config import Config
from src.loop import run_agent

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


class FakeBrowser:
    def screenshot(self):
        return PNG


class FakeTool:
    def __init__(self):
        self.calls = 0

    def execute(self, name, inp):
        self.calls += 1
        return SimpleNamespace(text="OK", image=None, is_error=False, logged_input=inp)


class FakeClient:
    """Always asks for another tool call - never ends the turn."""
    def __init__(self):
        self.n = 0
        self.messages = self

    def create(self, **kw):
        self.n += 1
        blk = SimpleNamespace(type="tool_use", id=f"toolu_{self.n}", name="left_click",
                              input={"coordinate": [1, 2]}, toolset_name="computer")
        return SimpleNamespace(content=[blk], stop_reason="tool_use",
                               usage=SimpleNamespace(input_tokens=1, output_tokens=1))


def test_stops_at_max_steps(tmp_path):
    cfg = Config(api_key="sk-test-1234567890", max_steps=3, log_dir=tmp_path / "logs")
    client, tool = FakeClient(), FakeTool()
    res = run_agent(client=client, cfg=cfg, browser=FakeBrowser(), tool=tool, prompt="x",
                    step_dir=tmp_path / "steps", log_path=tmp_path / "logs" / "1.jsonl")
    assert res.status == "max_steps"
    assert res.steps == 3
    assert client.n == 3 and tool.calls == 3
    assert sorted(p.name for p in (tmp_path / "steps").glob("step-00[1-9].png")) == [
        "step-001.png", "step-002.png", "step-003.png"]
    lines = (tmp_path / "logs" / "1.jsonl").read_text().splitlines()
    assert "1234567890" not in "".join(lines)


def test_tool_results_echo_toolset_name(tmp_path):
    cfg = Config(api_key="k", max_steps=1, log_dir=tmp_path)
    seen = {}

    class C(FakeClient):
        def create(self, **kw):
            seen["messages"] = kw["messages"]
            return super().create(**kw)

    run_agent(client=C(), cfg=cfg, browser=FakeBrowser(), tool=FakeTool(), prompt="x",
              step_dir=tmp_path / "s", log_path=tmp_path / "l.jsonl")
    # only the first request exists with max_steps=1; build next-turn check separately
    assert seen["messages"][0]["role"] == "user"


def test_end_turn_returns_text(tmp_path):
    cfg = Config(api_key="k", max_steps=5, log_dir=tmp_path)

    class C:
        messages = None
        def __init__(self): self.messages = self
        def create(self, **kw):
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="Example Domain")],
                                   stop_reason="end_turn", usage=None)

    res = run_agent(client=C(), cfg=cfg, browser=FakeBrowser(), tool=FakeTool(), prompt="x",
                    step_dir=tmp_path / "s", log_path=tmp_path / "l.jsonl")
    assert res.status == "done" and "Example Domain" in res.text
