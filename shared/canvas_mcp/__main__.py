"""Entry point.

  python -m canvas_mcp                  run the MCP server over stdio (used by Claude Desktop and ChatGPT's tunnel)
  python -m canvas_mcp install          setup wizard (run by the one-click installers)
  python -m canvas_mcp login            sign in to Canvas in a browser window
  python -m canvas_mcp token            store a Canvas access token instead of a browser sign-in
  python -m canvas_mcp gradescope-login sign in to Gradescope
  python -m canvas_mcp claude           register with Claude Desktop
  python -m canvas_mcp chatgpt-setup    set up the ChatGPT connector
  python -m canvas_mcp chatgpt          run the ChatGPT connector (restarts itself if it stops)
  python -m canvas_mcp chatgpt-autostart on|off   run it in the background at login
  python -m canvas_mcp check            verify the Canvas sign-in
"""
from __future__ import annotations

import asyncio
import getpass
import sys
import time


def _check() -> int:
    from .client import Canvas

    async def go():
        c = Canvas()
        try:
            me = await c.get("/users/self")
            courses = await c.get_all("/courses", {"state": ["available", "completed"]})
            print(f"OK ({c.mode} sign-in): {c.base} as {me.get('name')}; {len(courses)} courses visible.")
            return 0
        finally:
            await c.aclose()
    try:
        return asyncio.run(go())
    except Exception as e:  # noqa: BLE001
        print(f"FAILED: {e}")
        return 1


def _token() -> int:
    from .config import set_secret

    tok = getpass.getpass("Paste your Canvas access token (input is hidden): ").strip()
    if not tok:
        print("No token entered; nothing changed.")
        return 1
    set_secret("canvas_token", tok)
    print("Token saved to your system keychain.")
    return _check()


def _pause_if_detached() -> None:
    if sys.stdin is None or not sys.stdin.isatty():
        time.sleep(8)  # opened by the server in its own window: leave the result visible briefly


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "serve":
        from .server import run

        run()
        return
    if cmd == "install":
        from .setup import wizard

        sys.exit(wizard())
    if cmd in ("token", "setup"):
        sys.exit(_token())
    if cmd == "login":
        from .login import interactive_login

        rc = interactive_login()
        if rc == 0:
            rc = _check()
        _pause_if_detached()
        sys.exit(rc)
    if cmd == "gradescope-login":
        from .login import gradescope_login

        rc = gradescope_login()
        _pause_if_detached()
        sys.exit(rc)
    if cmd == "claude":
        from .setup import register_claude

        sys.exit(register_claude())
    if cmd == "chatgpt-setup":
        from .setup import setup_chatgpt

        sys.exit(setup_chatgpt())
    if cmd == "chatgpt":
        from .setup import run_chatgpt

        sys.exit(run_chatgpt(background="--background" in sys.argv))
    if cmd == "chatgpt-autostart":  # chatgpt-autostart on|off
        from .setup import set_autostart, start_background

        on = (sys.argv[2] if len(sys.argv) > 2 else "on") != "off"
        print(("Enabled: " if on else "Disabled: ") + str(set_autostart(on)))
        if on:
            start_background()
        sys.exit(0)
    if cmd == "check":
        sys.exit(_check())
    sys.exit(__doc__)


if __name__ == "__main__":
    main()
