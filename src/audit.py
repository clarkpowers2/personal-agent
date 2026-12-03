"""The audit record kept for every approval decision.

It says where the decision came from without storing who the sender was: the sender id is
hashed with a random salt kept in the state directory. A decision without a complete,
valid record is treated as a denial.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

SOURCES = ("telegram", "console")
SENDER_RE = re.compile(r"[0-9a-f]{16}")
SALT_FILE = "audit_salt"


def _salt(state_dir: Path) -> bytes:
    path = Path(state_dir) / SALT_FILE
    try:
        return bytes.fromhex(path.read_text().strip())
    except (OSError, ValueError):
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_bytes(16)
    try:  # exclusive create: two processes starting together end up with one salt
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return bytes.fromhex(path.read_text().strip())
    with os.fdopen(fd, "w") as f:
        f.write(value.hex())
    return value


def salted_hash(state_dir: Path, sender) -> str:
    return hashlib.sha256(_salt(state_dir) + str(sender).encode()).hexdigest()[:16]


def make_audit(state_dir: Path, source: str, sender, update_id: int | None = None,
               message_id: int | None = None, now: datetime | None = None) -> dict:
    return {"source": source, "update_id": update_id, "message_id": message_id,
            "sender": salted_hash(state_dir, sender),
            "at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")}


def valid_audit(audit) -> bool:
    """True only for a complete record. Telegram decisions must name the update and message."""
    if not isinstance(audit, dict) or set(audit) != {"source", "update_id", "message_id",
                                                     "sender", "at"}:
        return False
    if audit["source"] not in SOURCES or not isinstance(audit["sender"], str):
        return False
    if not SENDER_RE.fullmatch(audit["sender"]):
        return False
    try:
        datetime.fromisoformat(audit["at"])
    except (TypeError, ValueError):
        return False
    ids = (audit["update_id"], audit["message_id"])
    if audit["source"] == "telegram":
        return all(isinstance(i, int) and not isinstance(i, bool) for i in ids)
    return ids == (None, None)
