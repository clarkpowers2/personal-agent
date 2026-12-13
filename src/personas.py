"""Personas: a named instruction set that applies to one task only.

Only the fixed names below can be loaded. A name from the user is looked up in NAMES; it is
never used to build a path, so `../x`, `/etc/passwd` or `a/b` are simply unknown names.
A persona changes tone and focus only: it is added to the system prompt after the built-in
rules and cannot touch approvals, allowlists, permissions or tools (those live in code).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

NAMES = ("architect", "rainmaker", "sentinel", "builder", "ambassador", "professor")
PERSONAS_DIR = Path(__file__).resolve().parent.parent / "personas"
PROTOCOL_FILE = "_protocol.md"
MAX_BYTES = 20 * 1024
STUB_BODY = "STUB: persona text not yet provided. This adds no instructions."


class PersonaError(ValueError):
    """Unknown name, or a persona file that cannot be used."""


def names_list() -> str:
    return ", ".join(NAMES)


def unknown_reply() -> str:
    return f"Unknown persona. Valid names: {names_list()}. No task was queued."


def unavailable_reply(name: str) -> str:
    """A valid name whose file cannot be used. `name` is one of NAMES, never free text."""
    return f"Persona {name} is unavailable: its file cannot be used. No task was queued."


def _read(directory: Path, filename: str) -> str:
    """Body of one fixed file. `filename` always comes from NAMES or PROTOCOL_FILE."""
    path = directory / filename
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_BYTES + 1)
    except OSError as e:
        raise PersonaError(f"cannot read {filename}: {type(e).__name__}") from None
    if len(raw) > MAX_BYTES:
        raise PersonaError(f"{filename} is larger than {MAX_BYTES // 1024} KB")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise PersonaError(f"{filename} is not valid UTF-8") from None
    if text.startswith("---"):  # frontmatter: name and description, then the body
        parts = text.split("\n---", 1)
        if len(parts) != 2:
            raise PersonaError(f"{filename} has unterminated frontmatter")
        text = parts[1].split("\n", 1)[1] if "\n" in parts[1] else ""
    return text.strip()


@dataclass(frozen=True)
class Persona:
    name: str
    text: str        # protocol + persona body, or "" for a stub
    stub: bool

    def wrap_client(self, client):
        return _PersonaClient(client, self.text) if self.text else client


def load(name: str, directory: Path | None = None) -> Persona:
    if not isinstance(name, str) or name not in NAMES:  # exact match: no strip, no path text
        raise PersonaError(f"unknown persona; valid names: {names_list()}")
    directory = directory or PERSONAS_DIR
    body = _read(directory, f"{name}.md")
    if body == STUB_BODY or not body:
        log.info("persona %s: stub persona, no instructions added", name)
        return Persona(name, "", True)
    protocol = _read(directory, PROTOCOL_FILE)
    text = body if protocol in ("", STUB_BODY) else f"{protocol}\n\n{body}"
    return Persona(name, text, False)


def parse_task_as(argument: str) -> tuple[str, str] | None:
    """`as <name>: <task text>` -> (name, task text); None if it is not that form."""
    if argument[:3].lower() != "as " or ":" not in argument:
        return None
    name, _, task = argument[3:].partition(":")
    words = name.split()  # a persona name is one word; "as soon as possible: x" is a plain task
    if len(words) != 1:
        return None
    return words[0].lower(), task.strip()


class _PersonaClient:
    def __init__(self, client, text: str):
        self._client, self._text = client, text
        self.messages = self

    def create(self, **kwargs):
        system = kwargs.get("system")
        if isinstance(system, list):  # blocks: add ours as one more text block
            kwargs["system"] = [*system, {"type": "text", "text": self._text}]
        elif system is None or isinstance(system, str):
            kwargs["system"] = "\n\n".join(p for p in (system, self._text) if p)
        else:
            raise TypeError(f"unsupported system prompt type: {type(system).__name__}")
        return self._client.messages.create(**kwargs)
