"""A synchronous wrapper around one MCP connection.

The MCP library is asynchronous and the agent is not (Playwright's sync API owns the
main thread), so connections live on a background event loop (an anyio portal).
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from .registry import Connector

START_TIMEOUT = 30
CALL_TIMEOUT = 60
MAX_TOOL_PAGES = 20


@dataclass(frozen=True)
class RemoteTool:
    name: str
    description: str
    schema: dict
    write: bool


def is_write(tool) -> bool:
    """Read only if the server's annotations say readOnlyHint true; anything else writes."""
    return not (tool.annotations is not None and tool.annotations.read_only_hint is True)


@asynccontextmanager
async def _session(connector: Connector, env: dict, cwd: Path):
    # The server's stderr is discarded: it could print its credentials.
    with open(os.devnull, "w") as devnull:
        if connector.transport == "stdio":
            # The process gets a minimal environment plus only the variables it names.
            transport = stdio_client(StdioServerParameters(
                command=connector.command, args=list(connector.args), env=env, cwd=cwd),
                errlog=devnull)
        else:
            transport = streamable_http_client(connector.url)
        async with transport as streams:
            async with ClientSession(streams[0], streams[1],
                                     read_timeout_seconds=CALL_TIMEOUT) as session:
                with anyio.fail_after(START_TIMEOUT):
                    await session.initialize()
                yield session


class Connection:
    def __init__(self, portal, connector: Connector, env: dict, cwd: Path):
        self._portal = portal
        self._context = portal.wrap_async_context_manager(_session(connector, env, cwd))
        self._session = self._context.__enter__()

    def list_tools(self) -> list[RemoteTool]:
        async def collect():
            tools, params = [], None
            with anyio.fail_after(START_TIMEOUT):
                for _ in range(MAX_TOOL_PAGES):
                    page = await self._session.list_tools(params=params)
                    tools.extend(page.tools)
                    if not page.next_cursor:
                        break
                    params = {"cursor": page.next_cursor}
            return tools

        return [RemoteTool(t.name, t.description or "", dict(t.input_schema or {}), is_write(t))
                for t in self._portal.call(collect)]

    def call(self, name: str, arguments: dict) -> tuple[str, bool]:
        """(text, is_error) from one tool call."""
        async def invoke():
            with anyio.fail_after(CALL_TIMEOUT):
                return await self._session.call_tool(name, arguments)

        result = self._portal.call(invoke)
        parts = [c.text if c.type == "text" else f"[{c.type} content omitted]"
                 for c in result.content]
        return "\n".join(parts) or "(no output)", bool(result.is_error)

    def close(self) -> None:
        self._context.__exit__(None, None, None)


def describe_error(error: BaseException) -> str:
    """The innermost exception of a (possibly grouped) failure, on one line."""
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    return f"{type(error).__name__}: {error}".replace("\n", " ")[:300]
