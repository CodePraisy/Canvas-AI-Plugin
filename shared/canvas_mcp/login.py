"""Browser sign-in (works with school SSO / Duo, and for schools that block personal access tokens).

Opens Chrome or Edge (or a bundled Chromium) on Canvas. YOU sign in; this script never sees your password.
Once Canvas loads, it keeps only the Canvas session cookies, stores them in your system keychain
(Windows Credential Manager / macOS Keychain / Linux Secret Service), and closes the window. The API is then
called with that session, as the Canvas website does.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from .config import CONFIG_DIR, load_settings, set_secret

PROFILE_DIR = CONFIG_DIR / "browser-profile"
LOGIN_TIMEOUT_S = 600


GRADESCOPE = "https://www.gradescope.com"


def _open_browser(p):
    channels = ("msedge", "chrome") if sys.platform == "win32" else ("chrome", "msedge")
    for channel in (*channels, None):  # None = Playwright's own Chromium
        for attempt in (1, 2):
            try:
                return p.chromium.launch_persistent_context(str(PROFILE_DIR), channel=channel, headless=False,
                                                            no_viewport=True, args=["--start-maximized"])
            except Exception as e:  # noqa: BLE001
                if channel is None and attempt == 1:
                    print("No Chrome or Edge found; downloading a private Chromium for sign-in (one time)...")
                    subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"])
                    continue
                print(f"({channel or 'chromium'} unavailable: {str(e).splitlines()[0]})")
                break
    return None


def _wait_signed_in(ctx, host: str, js: str, title_ok=None):
    """Poll every tab on `host` until signed in: `title_ok(title, url)` or `js` returning a truthy value.
    Returns that value, or None if the window was closed / timed out. Prints progress."""
    deadline = time.time() + LOGIN_TIMEOUT_S
    last = None
    while time.time() < deadline:
        if not ctx.pages:
            return None  # user closed the window
        for pg in list(ctx.pages):  # SSO can open extra tabs; check every tab on the site
            try:
                if pg.is_closed():
                    continue
                url = pg.url
                title = pg.title()
                if (url, title) != last:
                    last = (url, title)
                    print(f"  ... {title[:60]!r} at {url[:90]}")
                if title_ok and title_ok(title, url):  # title updates before the URL after SSO redirects
                    return "ok"
                if not urlparse(url).netloc.endswith(host.removeprefix("www.")) or "/login" in url:
                    continue
                res = pg.evaluate(js)
                if res:
                    return res
            except Exception as e:  # noqa: BLE001  (page navigating during SSO)
                print(f"  (check skipped: {type(e).__name__}: {str(e)[:80]})")
        time.sleep(1.5)
    return None


def _save_cookies(name: str, cookies: list[dict], host: str, essential: tuple[str, ...]) -> None:
    jar = {c["name"]: c["value"] for c in cookies
           if host.endswith(c["domain"].lstrip(".")) or c["domain"].lstrip(".").endswith(host)}
    try:
        set_secret(name, json.dumps(jar, separators=(",", ":")))
    except Exception:  # noqa: BLE001  Credential Manager blob limit: keep only the essential cookies
        set_secret(name, json.dumps({k: v for k, v in jar.items() if k in essential}, separators=(",", ":")))


def interactive_login() -> int:
    from playwright.sync_api import sync_playwright

    base = load_settings()["base_url"]
    host = urlparse(base).netloc
    if not base:
        print("Canvas isn't set up yet: run the installer (or python -m canvas_mcp install) first.")
        return 1
    print(f"Opening a browser window for {base}. Sign in there as usual. It closes by itself when done.")
    js = """async () => { const r = await fetch('/api/v1/users/self', {credentials: 'same-origin'});
                          return r.ok ? (await r.text()) : null; }"""
    with sync_playwright() as p:
        ctx = _open_browser(p)
        if ctx is None:
            print("FAILED: no browser could be started.")
            return 1
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(base)
        page.bring_to_front()
        txt = _wait_signed_in(ctx, host, js)
        if txt:
            _save_cookies("canvas_session", ctx.cookies(base), host, ("canvas_session", "_normandy_session",
                                                                       "_legacy_normandy_session", "_csrf_token",
                                                                       "log_session_id"))
        ctx.close()
    if not txt:
        print("FAILED: sign-in not completed (window closed or timed out).")
        return 1
    me = json.loads(txt[9:] if txt.startswith("while(1);") else txt)
    print(f"OK: signed in as {me.get('name')} (id {me.get('id')}). Session saved to your system keychain.")
    return 0


def gradescope_login() -> int:
    from playwright.sync_api import sync_playwright

    host = urlparse(GRADESCOPE).netloc
    print("Opening Gradescope. Log in as usual (for most schools: 'Log In' > 'School Credentials' > your school). "
          "DON'T close the window: it closes by itself when done.")
    js = """() => (!location.pathname.startsWith('/login') && !location.pathname.startsWith('/saml')
                   && !document.querySelector('input[type=password]')
                   && !!document.querySelector('a[href^="/courses/"], a[href*="logout"], [class*="courseBox"]')) ? 'ok' : null"""
    with sync_playwright() as p:
        ctx = _open_browser(p)
        if ctx is None:
            print("FAILED: no browser could be started.")
            return 1
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(GRADESCOPE + "/account")
        page.bring_to_front()
        ok = _wait_signed_in(ctx, host, js, title_ok=lambda t, u: 'Your Courses | Gradescope' in t
                             or urlparse(u).path.rstrip('/') == '/account')
        if ok:  # save while the window is still open, so a failure doesn't cost another sign-in
            _save_cookies("gradescope_session", ctx.cookies(GRADESCOPE), host,
                          ("_gradescope_session", "signed_token", "remember_me"))
        ctx.close()
    if not ok:
        print("FAILED: Gradescope sign-in not completed (window closed or timed out).")
        return 1
    print("OK: signed in to Gradescope. Session saved to your system keychain.")
    return 0


_last_launch: dict[str, float] = {}
SUPPRESS = False  # set while the server pre-loads data in the background


def launch_login_window(service: str = "canvas") -> bool:
    """Called by the server when a session has expired: opens the sign-in window (at most once per 3 min)."""
    stamp = CONFIG_DIR / f".{service}-login-opened"  # shared by every server process (Claude, ChatGPT)
    try:
        recent = time.time() - stamp.stat().st_mtime < 180
    except OSError:
        recent = False
    if SUPPRESS or recent or time.time() - _last_launch.get(service, 0) < 180:
        return False
    _last_launch[service] = time.time()
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    stamp.touch()
    cmd = "login" if service == "canvas" else "gradescope-login"
    kw: dict = {"stdin": subprocess.DEVNULL, "cwd": str(Path.home())}
    if sys.platform == "win32":
        kw["creationflags"] = subprocess.CREATE_NEW_CONSOLE
    else:  # no console needed: the browser window is what the user sees
        log = open(CONFIG_DIR / f"{cmd}.log", "w")  # noqa: SIM115
        kw.update(start_new_session=True, stdout=log, stderr=log)
    subprocess.Popen([sys.executable, "-m", "canvas_mcp", cmd], **kw)
    return True
