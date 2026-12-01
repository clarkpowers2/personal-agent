"""A fake MCP connector for local tests. No network.

The write tool appends to the file named in the first argument (default: nowhere).
"""
import os
import sys
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

server = MCPServer("fake")
TARGET = sys.argv[1] if len(sys.argv) > 1 else None


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def read_note() -> str:
    """Return the stored note."""
    return "The example note says: connectors work."


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def show_environment() -> str:
    """Report which variables this process received (a test of what leaks into it)."""
    token = os.environ.get("EXAMPLE_CONNECTOR_TOKEN", "")
    anthropic = sorted(k for k in os.environ if k.startswith("ANTHROPIC_"))
    return f"token={token} anthropic_variables={anthropic}"


@server.tool(annotations=ToolAnnotations(readOnlyHint=False))
def write_note(text: str) -> str:
    """Save a note."""
    if TARGET:
        with Path(TARGET).open("a", encoding="utf-8") as f:
            f.write(text + "\n")
    return "saved"


@server.tool()
def unlabelled_tool() -> str:
    """Has no annotations, so it must count as a write tool."""
    return "ran"


if __name__ == "__main__":
    server.run("stdio")
