"""Settings and credentials.

Secrets (Canvas token or browser session, Gradescope session, OpenAI tunnel key) live in the OS credential
store via `keyring` (Windows Credential Manager / macOS Keychain / Linux Secret Service). Non-secret settings
live in ~/.canvas_mcp/config.json.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import keyring

SERVICE = "canvas-mcp"
CONFIG_DIR = Path.home() / ".canvas_mcp"
CONFIG_FILE = CONFIG_DIR / "config.json"

DEFAULTS = {
    "base_url": "",
    "school": "",
    "download_dir": str(Path.home() / "Downloads" / "Canvas"),
}


def load_settings() -> dict:
    data = dict(DEFAULTS)
    if CONFIG_FILE.exists():
        data.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    for env, key in (("CANVAS_BASE_URL", "base_url"), ("CANVAS_DOWNLOAD_DIR", "download_dir")):
        if os.environ.get(env):
            data[key] = os.environ[env]
    data["base_url"] = (data["base_url"] or "").rstrip("/")
    return data


def save_settings(**updates) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    data = json.loads(CONFIG_FILE.read_text(encoding="utf-8")) if CONFIG_FILE.exists() else {}
    data.update(updates)
    CONFIG_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


_CHUNK = 1000  # Windows Credential Manager holds at most 2560 bytes (1280 UTF-16 chars) per entry


def get_secret(name: str) -> str | None:
    v = keyring.get_password(SERVICE, name)
    if v and v.startswith("__chunks__:"):
        parts = [keyring.get_password(SERVICE, f"{name}#{i}") for i in range(int(v.split(":", 1)[1]))]
        return None if any(p is None for p in parts) else "".join(parts)
    return v


def set_secret(name: str, value: str) -> None:
    """Store a secret, split across several entries when too long for one."""
    if len(value) <= _CHUNK:
        keyring.set_password(SERVICE, name, value)
        return
    parts = [value[i:i + _CHUNK] for i in range(0, len(value), _CHUNK)]
    for i, p in enumerate(parts):
        keyring.set_password(SERVICE, f"{name}#{i}", p)
    keyring.set_password(SERVICE, name, f"__chunks__:{len(parts)}")


def get_auth() -> tuple[str, object]:
    """('token', str) if an access token is stored, else ('session', {cookie: value}) from browser sign-in."""
    tok = os.environ.get("CANVAS_TOKEN") or get_secret("canvas_token")
    if tok:
        return "token", tok
    sess = get_secret("canvas_session")
    if sess:
        return "session", json.loads(sess)
    raise NotSignedIn()


class NotSignedIn(RuntimeError):
    def __init__(self):
        super().__init__("Not signed in to Canvas. A sign-in window has been opened on the user's computer; "
                         "ask them to sign in there, then retry.")
