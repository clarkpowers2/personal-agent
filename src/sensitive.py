"""Recognises text that looks like a secret, so that memory can refuse to store it.

Pattern matching, so it errs towards refusing and still cannot catch everything: a
password that is an ordinary word, written without saying it is one, looks like any word.
A reason returned here names the kind of secret only, never the text.
"""
from __future__ import annotations

import re
import unicodedata

PASSWORD = "a password"
API_KEY = "an API key"
TOKEN = "a token"
CARD = "a card number"
BANK = "a bank account number"
SSN = "a Social Security number"
CONFIGURED = "one of the agent's own keys or tokens"

_I = re.IGNORECASE
_LINK = r"[\s:=#-]*(?:(?:is|number|num|no\.?|ends?\s+in|ending(?:\s+in)?)[\s:=#.-]*)*"

PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    # any mention of a password is refused, with or without a value beside it
    (PASSWORD, re.compile(r"pass[\s_-]*(?:word|wd|code|phrase)s?(?![a-z])|\bpwd\b|\bpw\s*[:=]", _I)),
    (PASSWORD, re.compile(r"\bpin(?:\s*(?:code|number))?" + _LINK + r"\d{3,}", _I)),
    (PASSWORD, re.compile(r"\b[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@", _I)),  # user:pass@host

    (API_KEY, re.compile(r"\b(?:sk|pk|rk)[-_](?:live|test|ant|proj)?[-_]?[A-Za-z0-9_-]{8,}")),
    (API_KEY, re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{20,}")),
    (API_KEY, re.compile(r"\b(?:api|secret|private|access)[\s_-]*key\b", _I)),
    (API_KEY, re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")),

    (TOKEN, re.compile(r"\b(?:gh[pousr]_|github_pat_|xox[abposr]-|whsec_|glpat-)[A-Za-z0-9_-]{8,}")),
    (TOKEN, re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+")),          # JWT
    (TOKEN, re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}")),                     # Telegram bot
    (TOKEN, re.compile(r"\b(?:access|auth|refresh|api|bot|session)[\s_-]*token\b", _I)),
    (TOKEN, re.compile(r"\b(?:client[\s_-]*)?secret\s*(?:is\b|[:=])", _I)),
    (TOKEN, re.compile(r"\btoken\s*(?:is\b|[:=])", _I)),
    (TOKEN, re.compile(r"\bbearer\s+[A-Za-z0-9._~+/=-]{12,}", _I)),

    (SSN, re.compile(r"(?<!\d)\d{3}([- .])\d{2}\1\d{4}(?!\d)")),
    (SSN, re.compile(r"\b(?:ssn|social\s*security)\b\D{0,20}\d{4}", _I)),

    (CARD, re.compile(r"(?<!\d)\d{4}([- .])\d{4}\1\d{4}\1\d{1,7}(?!\d)")),
    (CARD, re.compile(r"(?<!\d)\d{4}([- .])\d{6}\1\d{5}(?!\d)")),            # 15-digit cards
    (CARD, re.compile(r"\b(?:card|cvv|cvc)\b" + _LINK + r"\d{3,}", _I)),

    (BANK, re.compile(r"\b(?:account|acct|a/c|routing|aba|sort\s*code|iban)\b" + _LINK
                      + r"\d(?:[ -]?\d){3,}", _I)),
    (BANK, re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")),  # IBAN
)

_SEPARATED_DIGITS = re.compile(r"\d(?:[ .-]?\d){12,}")
_LONG_DIGITS = re.compile(r"\d{9,}")
_WORD = re.compile(r"\S+")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_RANDOM_RUN = re.compile(r"[A-Za-z0-9_+=-]{20,}")


def _luhn(digits: str) -> bool:
    total = 0
    for i, d in enumerate(reversed(digits)):
        n = int(d) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def _classes(text: str) -> tuple[bool, bool, bool, bool]:
    return (any(c.islower() for c in text), any(c.isupper() for c in text),
            any(c.isdigit() for c in text), any(not c.isalnum() for c in text))


def find_secret(text: str) -> str | None:
    """The kind of secret the text seems to hold, or None."""
    # full-width digits and invisible characters must not get a number past the patterns
    text = "".join(c for c in unicodedata.normalize("NFKC", text)
                   if unicodedata.category(c) != "Cf")
    for kind, pattern in PATTERNS:
        if pattern.search(text):
            return kind
    for match in _SEPARATED_DIGITS.finditer(text):
        digits = re.sub(r"\D", "", match.group())
        if len(digits) <= 19 and _luhn(digits):
            return CARD
    if _LONG_DIGITS.search(text):  # unlabelled: could be an account, card or SSN
        return BANK
    for word in _WORD.findall(text):
        word = word.strip(".,;:!?()[]{}\"'")
        if "://" in word or word.lower().startswith("www."):
            word = word.partition("?")[2]  # only a link's query is likely to carry a key
        for run in _RANDOM_RUN.findall(word):
            lower, upper, digit, _ = _classes(run)
            if digit and (lower or upper) and not re.fullmatch(r"(?:[A-Za-z]+|\d+)(?:[-_](?:[A-Za-z]+|\d+))+", run):
                return TOKEN
        if len(word) >= 8 and all(_classes(word)) and "/" not in word and not _EMAIL.fullmatch(word):
            return PASSWORD  # mixed case, digits and symbols in one word
    return None
