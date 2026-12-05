"""Interactive installer steps, shared by the Windows / macOS / Linux one-click installers.

  python -m canvas_mcp install     full wizard (Canvas URL, sign-in, Gradescope, Claude Desktop, ChatGPT)
  python -m canvas_mcp claude      register with Claude Desktop only
  python -m canvas_mcp chatgpt-setup   set up the ChatGPT connector (OpenAI Secure MCP Tunnel)
  python -m canvas_mcp chatgpt     run the ChatGPT connector (keep it open while using ChatGPT)
"""
from __future__ import annotations

import getpass
import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import urlparse

from .config import CONFIG_DIR, get_secret, load_settings, save_settings, set_secret

TUNNEL_VERSION = "v0.0.22"
TUNNEL_REPO = "https://github.com/openai/tunnel-client/releases/download"
BIN_DIR = CONFIG_DIR / "bin"
PROFILE_DIR = CONFIG_DIR / "chatgpt-profile"
IS_WIN, IS_MAC = sys.platform == "win32", sys.platform == "darwin"


def _ask(prompt: str, default: str = "") -> str:
    v = input(f"{prompt}{f' [{default}]' if default else ''}: ").replace(chr(0xFEFF), "").strip()
    return v or default


def _yes(prompt: str, default: bool = True) -> bool:
    v = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not v else v.startswith("y")


def _normalize_url(u: str) -> str:
    u = u.strip()
    if not u:
        return ""
    if "://" not in u:
        u = "https://" + u
    host = urlparse(u).netloc.lower()
    return f"https://{host}" if re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}(:\d+)?", host) else ""


# ---------------- Claude Desktop ----------------
def claude_config_paths() -> list[Path]:
    home = Path.home()
    if IS_MAC:
        return [home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"]
    if not IS_WIN:
        return [Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")) / "Claude" / "claude_desktop_config.json"]
    local, roaming = Path(os.environ["LOCALAPPDATA"]), Path(os.environ["APPDATA"])
    found = list(local.glob("Claude-Data/*/claude_desktop_config.json"))  # Microsoft Store / MSIX build
    found += list((local / "Packages").glob("Claude_*/LocalCache/Roaming/Claude/claude_desktop_config.json"))
    std = roaming / "Claude" / "claude_desktop_config.json"  # classic installer build
    if std.exists() or std.parent.exists() or not found:
        found.append(std)
    return found


def register_claude() -> int:
    entry = {"command": sys.executable, "args": ["-m", "canvas_mcp"]}
    for cfg in claude_config_paths():
        data = {}
        if cfg.exists():
            shutil.copy2(cfg, cfg.with_name(f"claude_desktop_config.backup-{time.strftime('%Y%m%d-%H%M%S')}.json"))
            try:
                data = json.loads(cfg.read_text(encoding="utf-8") or "{}")
            except json.JSONDecodeError:
                print(f"  ! {cfg} is not valid JSON; skipped (fix it or delete it, then rerun).")
                continue
        cfg.parent.mkdir(parents=True, exist_ok=True)
        data.setdefault("mcpServers", {})["canvas"] = entry
        cfg.write_text(json.dumps(data, indent=2), encoding="utf-8")
        print(f"  Registered in {cfg}")
    print("  Fully quit Claude Desktop (tray/menu bar icon > Quit) and reopen it to load Canvas.")
    return 0


# ---------------- ChatGPT (OpenAI Secure MCP Tunnel) ----------------
def _tunnel_asset() -> str:
    osname = "windows" if IS_WIN else "darwin" if IS_MAC else "linux"
    arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "amd64"
    return f"tunnel-client-{TUNNEL_VERSION}-{osname}-{arch}.zip"


def tunnel_exe() -> Path:
    return BIN_DIR / ("tunnel-client.exe" if IS_WIN else "tunnel-client")


def install_tunnel_client() -> Path:
    import httpx

    exe = tunnel_exe()
    if exe.exists():
        return exe
    asset = _tunnel_asset()
    print(f"  Downloading OpenAI tunnel-client {TUNNEL_VERSION} ({asset}) from github.com/openai/tunnel-client ...")
    with httpx.Client(follow_redirects=True, timeout=120) as c:
        sums = c.get(f"{TUNNEL_REPO}/{TUNNEL_VERSION}/SHA256SUMS.txt").raise_for_status().text
        data = c.get(f"{TUNNEL_REPO}/{TUNNEL_VERSION}/{asset}").raise_for_status().content
    want = next((ln.split()[0] for ln in sums.splitlines() if ln.strip().endswith(asset)), None)
    got = hashlib.sha256(data).hexdigest()
    if not want or want.lower() != got:
        raise RuntimeError(f"Checksum mismatch for {asset}; not installing it.")
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        member = next(n for n in z.namelist() if Path(n).name in ("tunnel-client", "tunnel-client.exe"))
        exe.write_bytes(z.read(member))
    if not IS_WIN:
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        if IS_MAC:
            subprocess.run(["xattr", "-d", "com.apple.quarantine", str(exe)], capture_output=True)
    print(f"  Checksum verified; installed {exe}")
    return exe


def setup_chatgpt() -> int:
    print("""
ChatGPT connects to this computer through OpenAI's Secure MCP Tunnel (outbound only; no open ports).
You need a ChatGPT plan with developer mode / custom connectors. In ChatGPT:
  1. ChatGPT Settings > Apps & Connectors > Advanced: turn on Developer mode.
  2. Create a tunnel at https://platform.openai.com/settings/organization/tunnels and copy its id (tunnel_...).
  3. Create an API key at https://platform.openai.com/settings/organization/api-keys
""")
    tid = _ask("Tunnel id (tunnel_...)").strip()
    if not tid.startswith("tunnel_"):
        print("  That doesn't look like a tunnel id; ChatGPT setup skipped. Rerun later with: chatgpt-setup")
        return 1
    key = getpass.getpass("OpenAI API key for the tunnel (input hidden): ").strip()
    if not key:
        print("  No key entered; ChatGPT setup skipped.")
        return 1
    set_secret("openai_tunnel_key", key)
    exe = install_tunnel_client()
    cmd = f'"{Path(sys.executable).as_posix()}" -m canvas_mcp'
    r = subprocess.run([str(exe), "init", "--force", "--profile", "canvas", "--profile-dir", str(PROFILE_DIR),
                        "--tunnel-id", tid, "--health-listen-addr", "127.0.0.1:8765", "--mcp-command", cmd])
    if r.returncode != 0:
        print("  tunnel-client init failed (see above).")
        return 1
    save_settings(chatgpt=True)
    launcher = make_chatgpt_launcher()
    print(f"""
  ChatGPT connector ready. To use it:
   - Start it with "{launcher.name}" (on your Desktop); keep that window open while you use ChatGPT.
   - In ChatGPT: chatgpt.com/plugins > + > Add custom MCP server; Connection: Tunnel, pick your tunnel,
     Authentication: none.""")
    return 0


def make_chatgpt_launcher() -> Path:
    desk = Path.home() / "Desktop"
    desk = desk if desk.exists() else Path.home()
    py = sys.executable
    if IS_WIN:
        p = desk / "Start Canvas for ChatGPT.cmd"
        p.write_text(f'@echo off\r\ntitle Canvas for ChatGPT\r\n"{py}" -m canvas_mcp chatgpt\r\npause\r\n', encoding="utf-8")
    else:
        p = desk / ("Start Canvas for ChatGPT.command" if IS_MAC else "start-canvas-for-chatgpt.sh")
        p.write_text(f'#!/bin/sh\nexec "{py}" -m canvas_mcp chatgpt\n', encoding="utf-8")
        p.chmod(0o755)
    return p


def run_chatgpt() -> int:
    exe = tunnel_exe()
    key = get_secret("openai_tunnel_key")
    if not exe.exists() or not key or not PROFILE_DIR.exists():
        print("ChatGPT connector isn't set up yet. Run: python -m canvas_mcp chatgpt-setup")
        return 1
    print("Canvas connector for ChatGPT is running. Keep this window open while you use ChatGPT (Ctrl+C to stop).")
    print("Status page: http://127.0.0.1:8765/ui")
    env = dict(os.environ, CONTROL_PLANE_API_KEY=key)  # this process only; never written to disk
    try:
        return subprocess.call([str(exe), "run", "--profile", "canvas", "--profile-dir", str(PROFILE_DIR)], env=env)
    except KeyboardInterrupt:
        return 0


# ---------------- wizard ----------------
def wizard() -> int:
    from .__main__ import _check
    from .login import gradescope_login, interactive_login

    s = load_settings()
    print("=" * 64 + "\n Canvas AI Plugin setup\n" + "=" * 64)
    print("\n1) Your school's Canvas address (the site you log in to, e.g. canvas.myschool.edu"
          " or myschool.instructure.com)")
    while True:
        base = _normalize_url(_ask("   Canvas URL", s.get("base_url") or ""))
        if base:
            break
        print("   That isn't a web address like canvas.myschool.edu; try again.")
    school = _ask("   School name (optional)", s.get("school") or "")
    save_settings(base_url=base, school=school)

    print("\n2) Sign in to Canvas")
    print("   a) Browser sign-in (recommended: works with school SSO/Duo; you log in yourself)")
    print("   b) Paste a Canvas access token (Account > Settings > + New Access Token, if your school allows it)")
    if _ask("   Choose a or b", "a").lower().startswith("b"):
        tok = getpass.getpass("   Access token (input hidden): ").strip()
        if tok:
            set_secret("canvas_token", tok)
    else:
        interactive_login()
    ok = _check() == 0
    if not ok:
        print("   Sign-in didn't work yet. You can retry later with the installer, or the AI will open the "
              "sign-in window when it needs it.")

    print("\n3) Gradescope (optional: many classes post work and grades there)")
    if _yes("   Connect Gradescope now?", True):
        gradescope_login()

    print("\n4) Claude Desktop")
    if claude_config_paths() and _yes("   Add Canvas to Claude Desktop?", True):
        register_claude()

    print("\n5) ChatGPT (optional; needs developer mode and an OpenAI API key)")
    if _yes("   Set up ChatGPT now?", False):
        setup_chatgpt()

    print("\nAll set. Ask your AI things like \"what's due this week?\" or \"what's my grade in calculus?\".")
    print("Files you download go to " + str(s.get("download_dir")))
    return 0
