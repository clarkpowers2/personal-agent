"""Configuration. This is the only module that reads environment variables."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, quote_plus
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values, load_dotenv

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
    desktop_apps: tuple = ("mousepad",)
    display: str = ":99"
    desktop_enabled: bool = False
    desktop_run_as: str = "agentdesk"
    project_root: Path = PROJECT_ROOT
    env_file: Path = PROJECT_ROOT / ".env"
    connectors_file: Path = PROJECT_ROOT / "connectors.toml"
    skills_dir: Path = PROJECT_ROOT / "skills"
    secrets: tuple = ()  # connector credential values, only so redact() can hide them
    approval_mode: str = "auto_deny"
    approval_timeout: float = 600  # seconds the console mode waits for a decision
    console_token: str = ""
    console_port: int = 8788
    telegram_token: str = ""  # never printed; redact() hides it
    state_dir: Path = PROJECT_ROOT / "state"
    memory: tuple = ()  # (number, text) of saved memory items, only so they can be hidden
    timezone: str = "America/New_York"  # zone for routine times (TIMEZONE; IANA name)

    def __repr__(self) -> str:  # never leak the key through repr/logging
        return (
            f"Config(api_key={mask_key(self.api_key)!r}, model={self.model!r}, "
            f"max_steps={self.max_steps}, workspace_dir={str(self.workspace_dir)!r}, "
            f"log_dir={str(self.log_dir)!r}, allowed_domains={self.allowed_domains!r})"
        )

    def redact(self, text: str) -> str:
        """Replace the API key and any connector credential in text with a masked form."""
        masks = {value: "****" for value in self.secrets if value}
        if self.console_token:
            masks[self.console_token] = "****"
        if self.telegram_token:
            masks[self.telegram_token] = "****"
        if self.api_key:
            masks[self.api_key] = mask_key(self.api_key)
        for value in sorted(masks, key=len, reverse=True):
            # also as it appears inside a JSON log line
            for form in (value, json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]):
                text = text.replace(form, masks[value])
        return text

    def hide_memory(self, text: str) -> str:
        """Replace the text of any saved memory item with its number.

        Finds an item quoted whole (any case or spacing, also JSON- or URL-encoded), not a
        part of one or a rewording. For logs and approval cards; results are not changed.
        """
        for number, item in sorted(self.memory, key=lambda m: len(m[1]), reverse=True):
            for form in {item, json.dumps(item)[1:-1], json.dumps(item, ensure_ascii=False)[1:-1],
                         quote(item), quote(item, safe=""), quote_plus(item)}:
                pattern = r"\s+".join(re.escape(part) for part in form.split())
                if not pattern:
                    continue
                if form[0].isalnum():  # a short item must not blank out parts of words
                    pattern = r"(?<![^\W_])" + pattern
                if form[-1].isalnum():
                    pattern += r"(?![^\W_])"
                text = re.sub(pattern, f"[memory item {number}]", text, flags=re.IGNORECASE)
        return text


def desktop_env(display: str) -> dict:
    """Environment for processes that act on the virtual display.

    Drops everything that could lead a program to the host's own screen (Wayland,
    Sommelier, the session bus) and everything belonging to the API client.
    """
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("ANTHROPIC_", "WAYLAND_", "SOMMELIER_", "DISPLAY"))
        and k != "XAUTHORITY"
    }
    env.update(
        DISPLAY=display, GDK_BACKEND="x11", QT_QPA_PLATFORM="xcb", XDG_SESSION_TYPE="x11",
        # A single-instance app would otherwise hand the request to a copy of itself
        # already running on another display.
        DBUS_SESSION_BUS_ADDRESS="disabled:",
        GSETTINGS_BACKEND="memory",  # no settings service without the bus
    )
    return env


def _strict_bool(name: str, value: str | None) -> bool:
    """False if unset; otherwise only "true" or "false" (any case) is accepted."""
    if value is None:
        return False
    if value.strip().lower() not in ("true", "false"):
        raise ConfigError(f'{name} in .env must be "true" or "false", got {value!r}')
    return value.strip().lower() == "true"


def _resolve(value: str, default: Path) -> Path:
    if not value:
        return default
    p = Path(value).expanduser()
    return p if p.is_absolute() else PROJECT_ROOT / p


def load_config(env_file: str | os.PathLike | None = None, require_key: bool = True) -> Config:
    """Load .env (if present) and the process environment.

    Raises ConfigError with a clear message if ANTHROPIC_API_KEY is missing.
    """
    env_path = env_file if env_file else PROJECT_ROOT / ".env"
    load_dotenv(env_path, override=False)
    # DISPLAY and DESKTOP_ENABLED come from the .env file only. The shell's DISPLAY is the
    # user's own screen, and a stray variable must not be able to turn the desktop on.
    from_file = dotenv_values(env_path)
    display = (from_file.get("DISPLAY") or "").strip() or ":99"
    # A bare "DESKTOP_ENABLED" line parses as None: present but invalid, not unset.
    desktop_enabled = _strict_bool(
        "DESKTOP_ENABLED",
        (from_file["DESKTOP_ENABLED"] or "") if "DESKTOP_ENABLED" in from_file else None)

    # Console settings also come from the .env file only.
    approval_mode = (from_file.get("APPROVAL_MODE") or "").strip() or "auto_deny"
    if approval_mode not in ("auto_deny", "console", "telegram"):
        raise ConfigError('APPROVAL_MODE in .env must be "auto_deny", "console" or '
                          f'"telegram", got {approval_mode!r}')
    raw_port = (from_file.get("CONSOLE_PORT") or "").strip() or "8788"
    if not (raw_port.isascii() and raw_port.isdigit() and 0 < int(raw_port) < 65536):
        raise ConfigError(f"CONSOLE_PORT in .env must be a port number, got {raw_port!r}")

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

    zone_name = os.environ.get("TIMEZONE", "").strip() or "America/New_York"
    try:
        ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"TIMEZONE must be an IANA zone name, got {zone_name!r}") from None

    domains = os.environ.get("ALLOWED_DOMAINS", "").strip() or "example.com"
    apps = os.environ.get("DESKTOP_APPS", "").strip() or "mousepad"
    run_as = (from_file.get("DESKTOP_RUN_AS") or "").strip() or "agentdesk"
    return Config(
        env_file=Path(env_path),
        api_key=key,
        model=os.environ.get("ANTHROPIC_MODEL", "").strip() or "claude-sonnet-5-5",
        max_steps=max_steps,
        workspace_dir=_resolve(os.environ.get("WORKSPACE_DIR", "").strip(), PROJECT_ROOT / "workspace"),
        log_dir=_resolve(os.environ.get("LOG_DIR", "").strip(), PROJECT_ROOT / "logs"),
        allowed_domains=tuple(d.strip().lower() for d in domains.split(",") if d.strip()),
        chromium_path=os.environ.get("CHROMIUM_PATH", "").strip() or "/usr/bin/chromium",
        desktop_apps=tuple(a.strip() for a in apps.split(",") if a.strip()),
        display=display,
        desktop_enabled=desktop_enabled,
        desktop_run_as=run_as,
        approval_mode=approval_mode,
        console_token=(from_file.get("CONSOLE_TOKEN") or "").strip(),
        console_port=int(raw_port),
        telegram_token=(from_file.get("TELEGRAM_BOT_TOKEN") or "").strip(),
        timezone=zone_name,
    )
