"""The console API. Loopback only; every request needs the bearer token."""
from __future__ import annotations

import json
import re
import secrets
import sys
import threading
from contextlib import asynccontextmanager
from typing import Literal

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .audit import make_audit
from .config import Config, ConfigError
from .connectors.registry import NAME_RE
from .console_approvals import HEARTBEAT_SECONDS, heartbeat_path
from .tasks import (DESKTOP_DISABLED, FAILED, QUEUED, WAITING_APPROVAL, TaskStore)

HOST = "127.0.0.1"  # fixed on purpose: there is no setting that widens it
SCREENSHOT_RE = re.compile(r"step-[0-9]{3}\.png")


class NewTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1, max_length=20000)
    target: Literal["browser", "desktop"] = "browser"
    connectors: list[str] = Field(default_factory=list, max_length=20)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["allow", "deny"]
    # Optional: the id of the approval being answered, so that a late reply to one action
    # can never approve the next one.
    approval_id: int | None = None


def create_app(cfg: Config) -> FastAPI:
    if not cfg.console_token:
        raise ConfigError("CONSOLE_TOKEN is not set in .env; the console will not start.")
    expected = cfg.console_token.encode()
    store = TaskStore(cfg.workspace_dir)

    @asynccontextmanager
    async def lifespan(app):
        stop = threading.Event()
        beat = heartbeat_path(cfg.workspace_dir)

        def run():
            while True:
                beat.touch()
                if stop.wait(HEARTBEAT_SECONDS):
                    return

        thread = threading.Thread(target=run, name="console-heartbeat", daemon=True)
        beat.touch()
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()
            beat.unlink(missing_ok=True)  # the worker denies from now on

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def require_token(request: Request, call_next):
        # Runs before routing, so unknown paths are refused the same way.
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        given = token.strip().encode("utf-8", "surrogateescape")
        if not (secrets.compare_digest(given, expected) and scheme.lower() == "bearer"):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401,
                                headers={"WWW-Authenticate": "Bearer"})
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def find(task_id: int):
        task = store.get(task_id) if 0 < task_id < 2**63 else None
        if task is None:
            raise HTTPException(404, "No such task")
        return task

    def summary(task) -> dict:
        return {"id": task["id"], "created_at": task["created_at"], "status": task["status"],
                "target": task["target"], "prompt": cfg.redact(task["prompt"])}

    def screenshot_names(task_id: int) -> list[str]:
        folder = cfg.workspace_dir / "tasks" / str(task_id)
        return sorted(p.name for p in folder.glob("step-*.png") if SCREENSHOT_RE.fullmatch(p.name))

    def steps(task_id: int) -> list[dict]:
        try:
            lines = (cfg.log_dir / f"{task_id}.jsonl").read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        records = []
        for line in lines:
            try:
                records.append(json.loads(cfg.redact(line)))
            except ValueError:
                pass  # a line still being written
        return records

    @app.post("/api/tasks", status_code=201)
    def submit(new: NewTask):
        if not all(NAME_RE.fullmatch(name) for name in new.connectors):
            raise HTTPException(422, "Invalid connector name")
        if new.target == "desktop" and not cfg.desktop_enabled:
            task_id = store.create(new.prompt, status=FAILED, target="desktop", connectors=())
            store.finish(task_id, FAILED, DESKTOP_DISABLED)
        else:
            task_id = store.create(new.prompt, status=QUEUED, target=new.target,
                                   connectors=new.connectors)
        return {"id": task_id, "status": store.get(task_id)["status"]}

    @app.get("/api/tasks")
    def list_tasks():
        return {"tasks": [summary(t) for t in store.list()]}  # newest first

    @app.get("/api/tasks/{task_id}")
    def show(task_id: int):
        task = find(task_id)
        approval = None
        if task["status"] == WAITING_APPROVAL:
            approval = {"id": task["approval_id"], "action": task["approval_action"],
                        "expires_at": task["approval_expires"]}
        return {**summary(task),
                "result": None if task["result"] is None else cfg.redact(task["result"]),
                "connectors": json.loads(task["connectors"]), "approval": approval,
                "stop_requested": bool(task["stop_requested"]),
                "steps": steps(task_id), "screenshots": screenshot_names(task_id)}

    @app.get("/api/tasks/{task_id}/screenshots/{name:path}")
    def screenshot(task_id: int, name: str):
        find(task_id)
        if not SCREENSHOT_RE.fullmatch(name):
            raise HTTPException(404, "No such screenshot")
        folder = (cfg.workspace_dir / "tasks" / str(task_id)).resolve()
        path = (folder / name).resolve()
        if path.parent != folder or not path.is_file():  # also refuses links leading out
            raise HTTPException(404, "No such screenshot")
        return FileResponse(path, media_type="image/png")

    @app.post("/api/tasks/{task_id}/approval")
    def approve(task_id: int, body: Decision):
        find(task_id)
        audit = make_audit(cfg.state_dir, "console", "console-api")
        if not store.decide(task_id, body.decision, body.approval_id, audit):
            raise HTTPException(409, "The task is not waiting for this approval")
        return {"id": task_id, "decision": body.decision}

    @app.post("/api/tasks/{task_id}/stop")
    def stop_task(task_id: int):
        find(task_id)
        if not store.request_stop(task_id):
            raise HTTPException(409, "The task is not running")
        return {"id": task_id, "stop_requested": True}

    return app


def make_server(cfg: Config, port: int | None = None) -> uvicorn.Server:
    return uvicorn.Server(uvicorn.Config(
        create_app(cfg), host=HOST, port=cfg.console_port if port is None else port,
        access_log=False, proxy_headers=False, server_header=False, log_level="warning"))


def run_console(cfg: Config) -> int:
    server = make_server(cfg)
    original = server.startup

    async def startup(sockets=None):
        await original(sockets=sockets)
        if server.started:  # report the address the socket is really bound to
            for listener in server.servers:
                for sock in listener.sockets:
                    host, port = sock.getsockname()[:2]
                    print(f"Console API listening on http://{host}:{port} (this machine only)",
                          file=sys.stderr, flush=True)

    server.startup = startup
    server.run()
    return 0 if server.started else 1
