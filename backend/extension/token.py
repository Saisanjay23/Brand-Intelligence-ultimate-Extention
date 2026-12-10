"""The pairing secret the Chrome extension must present to connect.

Run `python -m backend.extension.token` to print it, then paste it into the
extension's options page once.

Kept in session/extension_token.txt (git-ignored) unless EXTENSION_TOKEN is
set. Anyone holding it can drive the analyst's logged-in Chrome through this
backend, so it is treated like a password: never logged in full, never served
over the HTTP API.
"""

from __future__ import annotations

import hmac
import secrets
from pathlib import Path

from backend.config.settings import settings


def _token_file() -> Path:
    return Path(settings.session_blob_path) / "extension_token.txt"


def get_token() -> str:
    """The configured token, else the stored one, else a new stored one."""
    configured = (settings.extension_token or "").strip()
    if configured:
        return configured
    path = _token_file()
    try:
        stored = path.read_text(encoding="utf-8").strip()
        if stored:
            return stored
    except FileNotFoundError:
        pass
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token + "\n", encoding="utf-8")
    return token


def token_matches(candidate: str) -> bool:
    """Constant-time comparison, so the check leaks nothing through timing."""
    if not candidate:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), get_token().encode("utf-8"))


if __name__ == "__main__":
    print(get_token())
