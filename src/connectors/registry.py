"""Reads connectors.toml and the credentials each connector names. No network access."""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
FIELDS = {"name", "transport", "command", "url", "args", "env", "permission", "enabled"}


class ConnectorError(RuntimeError):
    """Safe to show and store: never contains a credential value."""


@dataclass(frozen=True)
class Connector:
    name: str
    transport: str  # "stdio" | "http"
    permission: str  # "read" | "read_write"
    command: str = ""
    url: str = ""
    args: tuple = ()
    env: tuple = ()  # variable NAMES only
    enabled: bool = False


def load_registry(path: Path) -> dict[str, Connector]:
    """Connectors by name; empty if the file does not exist."""
    path = Path(path)
    if not path.exists():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as e:
        # The parser's message can quote the file, which might hold a pasted secret.
        line = getattr(e, "lineno", None)
        where = f" near line {line}" if line else ""
        raise ConnectorError(f"{path.name} cannot be read as TOML{where}") from None
    entries = data.get("connector", [])
    if set(data) - {"connector"} or not isinstance(entries, list):
        raise ConnectorError(f"{path.name} may only contain [[connector]] entries")
    registry: dict[str, Connector] = {}
    for number, entry in enumerate(entries, 1):
        connector = _parse(entry, f"{path.name} entry {number}")
        if connector.name in registry:
            raise ConnectorError(f"{path.name}: duplicate connector name {connector.name!r}")
        registry[connector.name] = connector
    return registry


def _parse(entry, where: str) -> Connector:
    # Error messages never repeat a value from the file.
    def fail(problem: str):
        raise ConnectorError(f"{where}: {problem}")

    if not isinstance(entry, dict):
        fail("must be a table")
    if set(entry) - FIELDS:
        fail(f"has an unknown field; allowed fields are {', '.join(sorted(FIELDS))}")
    name = entry.get("name")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        fail("name must be 1-32 characters of a-z, 0-9, '-' or '_'")
    transport = entry.get("transport")
    if transport not in ("stdio", "http"):
        fail('transport must be "stdio" or "http"')
    permission = entry.get("permission")
    if permission not in ("read", "read_write"):
        fail('permission must be "read" or "read_write"')
    enabled = entry.get("enabled", False)
    if not isinstance(enabled, bool):
        fail("enabled must be true or false (without quotes)")
    target = "command" if transport == "stdio" else "url"
    other = "url" if transport == "stdio" else "command"
    if not isinstance(entry.get(target), str) or not entry[target] or other in entry:
        fail(f"a {transport} connector needs {target!r} and no {other!r}")
    args, env = entry.get("args", []), entry.get("env", [])
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        fail("args must be a list of strings")
    if not isinstance(env, list) or not all(
            isinstance(v, str) and ENV_NAME_RE.fullmatch(v) for v in env):
        fail("env must be a list of variable NAMES (put the values in .env)")
    if any(v.upper().startswith("ANTHROPIC_") for v in env):
        fail("connectors may not be given ANTHROPIC_ variables")
    if transport == "http" and (env or args):
        fail("env and args are not supported for http connectors")
    return Connector(name=name, transport=transport, permission=permission, enabled=enabled,
                     command=entry.get("command", ""), url=entry.get("url", ""),
                     args=tuple(args), env=tuple(env))


def credentials(connector: Connector, env_file: Path) -> dict[str, str]:
    """Values of the connector's variables, read from the .env file only."""
    values = dotenv_values(env_file, interpolate=False)
    found = {}
    for name in connector.env:
        if not values.get(name):
            raise ConnectorError(
                f"connector {connector.name}: required variable {name} is not set in .env")
        found[name] = values[name]
    return found
