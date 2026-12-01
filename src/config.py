"""Configuration. This is the only module that reads environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class ConfigError(RuntimeError):
    pass


def mask_key(key: str | None) -> str:
    """First 4 characters + ****. Never returns the full key."""
    if not key:
        return "(unset)"
    return key[:4] + "****"


@dataclass(frozen=True)
class Config:
    api_key: str = ""
    model: str = "claude-sonnet-5-5"
    max_steps: int = 40
    workspace_dir: Path = PROJECT_ROOT / "workspace"
    log_dir: Path = PROJECT_ROOT / "logs"
    allowed_domains: tuple = ("example.com",)
    chromium_path: str = "/usr/bin/chromium"

    def __repr__(self) -> str:  # never leak the key through repr/logging
        return (
            f"Config(api_key={mask_key(self.api_key)!r}, model={self.model!r}, "
            f"max_steps={self.max_steps}, workspace_dir={str(self.workspace_dir)!r}, "
            f"log_dir={str(self.log_dir)!r}, allowed_domains={self.allowed_domains!r})"
        )

    def redact(self, text: str) -> str:
        """Replace any occurrence of the real key in text with its masked form."""
        if self.api_key and self.api_key in text:
            return text.replace(self.api_key, mask_key(self.api_key))
        return text


def _resolve(value: str, default: Path) -> Path:
    if not value:
        return default
    p = Path(value).expanduser()
    return p if p.is_absolute() else PROJECT_ROOT / p


def load_config(env_file: str | os.PathLike | None = None, require_key: bool = True) -> Config:
    """Load .env (if present) and the process environment.

    Raises ConfigError with a clear message if ANTHROPIC_API_KEY is missing.
    """
    load_dotenv(env_file if env_file else PROJECT_ROOT / ".env", override=False)

    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key and require_key:
        raise ConfigError(
            "ANTHROPIC_API_KEY is not set. Copy .env.example to .env and set "
            "ANTHROPIC_API_KEY, or export it in your shell."
        )

    raw_steps = os.environ.get("MAX_STEPS", "").strip() or "40"
    try:
        max_steps = int(raw_steps)
    except ValueError:
        raise ConfigError(f"MAX_STEPS must be an integer, got {raw_steps!r}") from None
    if max_steps < 1:
        raise ConfigError("MAX_STEPS must be at least 1")

    domains = os.environ.get("ALLOWED_DOMAINS", "").strip() or "example.com"
    return Config(
        api_key=key,
        model=os.environ.get("ANTHROPIC_MODEL", "").strip() or "claude-sonnet-5-5",
        max_steps=max_steps,
        workspace_dir=_resolve(os.environ.get("WORKSPACE_DIR", "").strip(), PROJECT_ROOT / "workspace"),
        log_dir=_resolve(os.environ.get("LOG_DIR", "").strip(), PROJECT_ROOT / "logs"),
        allowed_domains=tuple(d.strip().lower() for d in domains.split(",") if d.strip()),
        chromium_path=os.environ.get("CHROMIUM_PATH", "").strip() or "/usr/bin/chromium",
    )
