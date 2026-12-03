"""Agent loop: prompt + screenshot -> model -> execute tool_use -> tool_result + new screenshot."""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import anthropic

from .computer_tool import TOOLS, TOOLSET_NAME
from .config import Config
from .tasks import TaskStore

SYSTEM_PROMPT = (
    "You control a headless Chromium browser with a 1280x800 viewport through the computer "
    "tools. The browser has no address bar: use the `navigate` tool to open URLs. "
    "Take a screenshot to see the page. Do not enter passwords or payment details unless the "
    "task explicitly requires it; some actions need human approval and may be denied. "
    "When finished, reply with a concise plain-text answer."
)
HALT_TEXT = "Not executed: an earlier computer action in this turn failed."
MAX_TOKENS = 16000


@dataclass
class RunResult:
    status: str  # done | max_steps | refused | error | stopped
    text: str
    steps: int


def _b64(png: bytes) -> str:
    return base64.standard_b64encode(png).decode()


def _image_block(png: bytes) -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": _b64(png)}}


def _text_of(content) -> str:
    return "\n".join(b.text for b in content if getattr(b, "type", None) == "text").strip()


def _append_log(path: Path, cfg: Config, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {k: v if k in _OWN_FIELDS else _without_memory(cfg, v) for k, v in record.items()}
    line = cfg.redact(json.dumps(record, ensure_ascii=False, default=str))
    with open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")


# log fields the agent fills in itself: hiding memory there would only damage the log
_OWN_FIELDS = ("ts", "event", "model", "stop_reason", "screenshot")


def _without_memory(cfg: Config, value):
    if isinstance(value, str):
        return cfg.hide_memory(value)
    if isinstance(value, dict):
        return {k: _without_memory(cfg, v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_without_memory(cfg, v) for v in value]
    return value


def run_agent(*, client, cfg: Config, browser, tool, prompt: str,
              step_dir: Path, log_path: Path) -> RunResult:
    step_dir.mkdir(parents=True, exist_ok=True)
    first = browser.screenshot()
    (step_dir / "step-000.png").write_bytes(first)
    messages = [{"role": "user", "content": [{"type": "text", "text": prompt}, _image_block(first)]}]
    _append_log(log_path, cfg, {"ts": _now(), "event": "start", "model": cfg.model,
                                "max_steps": cfg.max_steps, "prompt": prompt})
    last_text = ""

    for step in range(1, cfg.max_steps + 1):
        try:
            resp = client.messages.create(
                model=cfg.model, max_tokens=MAX_TOKENS, system=SYSTEM_PROMPT,
                tools=TOOLS, messages=messages,
            )
        except anthropic.APIError as e:
            msg = cfg.redact(f"{type(e).__name__}: {e}")
            _append_log(log_path, cfg, {"ts": _now(), "step": step, "event": "api_error", "error": msg})
            return RunResult("error", msg, step - 1)

        messages.append({"role": "assistant", "content": resp.content})
        text = _text_of(resp.content)
        if text:
            last_text = text
        usage = getattr(resp, "usage", None)
        record = {"ts": _now(), "step": step, "stop_reason": resp.stop_reason, "text": text,
                  "usage": {"in": getattr(usage, "input_tokens", None),
                            "out": getattr(usage, "output_tokens", None)}, "tool_calls": []}

        if resp.stop_reason == "end_turn":
            _append_log(log_path, cfg, record)
            return RunResult("done", text, step - 1)
        if resp.stop_reason != "tool_use":
            _append_log(log_path, cfg, record)
            status = "refused" if resp.stop_reason == "refusal" else "stopped"
            return RunResult(status, text or f"Stopped: stop_reason={resp.stop_reason}", step - 1)

        results, halted, got_image = [], False, False
        for blk in [b for b in resp.content if getattr(b, "type", None) == "tool_use"]:
            is_custom = blk.name == "navigate"
            ts_name = getattr(blk, "toolset_name", None) or TOOLSET_NAME
            res = {"type": "tool_result", "tool_use_id": blk.id}
            if not is_custom:
                res["toolset_name"] = ts_name
            if halted:
                res.update(is_error=True, content=HALT_TEXT)
                record["tool_calls"].append({"name": blk.name, "skipped": True})
            else:
                out = tool.execute(blk.name, dict(blk.input or {}))
                record["tool_calls"].append({"name": blk.name, "input": out.logged_input,
                                             "is_error": out.is_error, "result": out.text})
                if out.is_error:
                    halted = True
                    res.update(is_error=True, content=out.text)
                elif out.image is not None:
                    got_image = True
                    res["content"] = [_image_block(out.image)]
                else:
                    res["content"] = [{"type": "text", "text": out.text}]
            results.append(res)

        shot = browser.screenshot()
        (step_dir / f"step-{step:03d}.png").write_bytes(shot)
        record["screenshot"] = f"step-{step:03d}.png"
        user_content = results
        if not got_image:  # always hand back a fresh screenshot
            last = results[-1]
            if last.get("is_error") or not isinstance(last.get("content"), list):
                user_content = results + [_image_block(shot)]
            else:
                last["content"].append(_image_block(shot))
        messages.append({"role": "user", "content": user_content})
        _append_log(log_path, cfg, record)

    final = last_text or f"Stopped: reached MAX_STEPS ({cfg.max_steps}) without a final answer."
    _append_log(log_path, cfg, {"ts": _now(), "event": "max_steps", "steps": cfg.max_steps})
    return RunResult("max_steps", final, cfg.max_steps)


def run_task(prompt: str, cfg: Config, client, browser, tool, store: TaskStore) -> tuple[int, RunResult]:
    task_id = store.create(prompt)
    step_dir = store.task_dir(task_id)
    log_path = cfg.log_dir / f"{task_id}.jsonl"
    try:
        result = run_agent(client=client, cfg=cfg, browser=browser, tool=tool, prompt=prompt,
                           step_dir=step_dir, log_path=log_path)
    except KeyboardInterrupt:
        store.finish(task_id, "interrupted", None)
        raise
    except Exception as e:
        msg = cfg.redact(f"{type(e).__name__}: {e}")
        store.finish(task_id, "error", msg)
        return task_id, RunResult("error", msg, 0)
    store.finish(task_id, result.status, cfg.redact(result.text))
    return task_id, result


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
