"""Human approval gates. Default answer is DENY."""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

PAYMENT_RE = re.compile(
    r"credit[\s_-]*card|debit[\s_-]*card|card[\s_-]*number|cc[\s_-]*num|cvv|cvc|"
    r"security[\s_-]*code|expir(?:y|ation)|\biban\b|payment|\bpay[\s_-]*now\b|"
    r"billing|check[\s_-]*out|place[\s_-]*order|purchase|buy[\s_-]*now",
    re.IGNORECASE,
)


# Terminal words match anywhere in the title, so "sh" also catches e.g. "Publish".
SENSITIVE_TITLE_RE = re.compile(
    r"password|bank|payment|checkout|terminal|xterm|console|shell|bash|sh", re.IGNORECASE)

# Terminal emulators give shell access: never launched, even if listed in DESKTOP_APPS.
BLOCKED_APPS = ("xterm",)


def is_blocked_app(app: str) -> bool:
    return Path(app).name in BLOCKED_APPS


def is_sensitive_title(title: str | None) -> bool:
    return bool(title and SENSITIVE_TITLE_RE.search(title))


def has_payment_words(text: str | None) -> bool:
    return bool(text and PAYMENT_RE.search(text))


def _default_ask(question: str) -> str:
    return input(question)


class Approvals:
    def __init__(self, allowed_domains=(), ask: Callable[[str], str] | None = None,
                 desktop_apps=()):
        self.desktop_apps = tuple(desktop_apps)
        self.allowed = tuple(d.lower().lstrip(".") for d in allowed_domains)
        self._ask = ask or _default_ask
        self._session_approved: set[str] = set()
        # replaces saved memory text with its item number in anything an approval shows
        self.hide: Callable[[str], str] = lambda text: text

    def confirm(self, reason: str, risky: bool = False) -> bool:
        """Ask y/N on the terminal. Anything but y/yes (including EOF) denies.

        `risky` marks an action that changes, sends, deletes, launches or enters secrets;
        channels that can may ask twice. The terminal prompt ignores it.
        """
        print(f"\n[APPROVAL REQUIRED] {self.hide(reason)}", file=sys.stderr)
        try:
            answer = self._ask("Allow? [y/N]: ")
        except (EOFError, KeyboardInterrupt):
            print("(no input - denied)", file=sys.stderr)
            return False
        return answer.strip().lower() in ("y", "yes")

    # --- domain allowlist -------------------------------------------------
    def _host_ok(self, host: str) -> bool:
        host = host.lower()
        pool = self.allowed + tuple(self._session_approved)
        return any(host == d or host.endswith("." + d) for d in pool)

    def check_navigation(self, url: str) -> bool:
        if url == "about:blank":
            return True
        host = urlparse(url).hostname or ""
        if host and self._host_ok(host):
            return True
        label = self.hide(host or url)[:80]
        if self.confirm(f"Navigate to a domain not in the allowlist: {label}"):
            if host:
                self._session_approved.add(host.lower())
            return True
        return False

    # --- field / form gates -----------------------------------------------
    def check_password_typing(self) -> bool:
        return self.confirm("About to type into a PASSWORD field.", risky=True)

    def check_payment_submit(self, form_summary: str) -> bool:
        return self.confirm(
            "About to submit a form that appears to involve payment: "
            + self.hide(form_summary)[:160].replace("\n", " "), risky=True
        )

    # --- desktop gates ------------------------------------------------------
    def check_window_typing(self, title: str) -> bool:
        if not is_sensitive_title(title):
            return True
        return self.confirm(
            "About to type into a sensitive window: " + self.hide(title)[:160].replace("\n", " "),
            risky=True)

    def check_launch(self, app: str) -> bool:
        if is_blocked_app(app):
            return self.confirm(
                "Launch a blocked app (terminal emulators give shell access): "
                f"{self.hide(app)[:80]!r}",
                risky=True)
        if app in self.desktop_apps:
            return True
        return self.confirm(f"Launch an app not in DESKTOP_APPS: {self.hide(app)[:80]!r}", risky=True)

    # --- connector gate -------------------------------------------------------
    def check_connector_write(self, tool: str, arguments: str) -> bool:
        """Every write call asks again; nothing is remembered."""
        return self.confirm(f"Connector write tool {tool} with arguments {arguments}",
                            risky=True)
