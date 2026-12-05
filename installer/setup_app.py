"""Canvas AI Plugin Setup (Windows .exe bootstrapper, built with PyInstaller; see installer/build.cmd).

Carries the plugin source inside the .exe. It installs uv if needed, creates a private Python environment in
%USERPROFILE%\\.canvas_mcp\\venv, installs the plugin there, and runs the setup wizard.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

APPDIR = Path.home() / ".canvas_mcp"
VENV = APPDIR / "venv"
PY = VENV / "Scripts" / "python.exe"


def bundled_source() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent)) / "shared"


def find_uv() -> str | None:
    for cand in (shutil.which("uv"), str(Path.home() / ".local" / "bin" / "uv.exe")):
        if cand and Path(cand).exists():
            return cand
    return None


def run(cmd: list[str]) -> None:
    r = subprocess.run(cmd)
    if r.returncode != 0:
        raise SystemExit(f"Step failed: {' '.join(cmd[:3])} ...")


def main() -> int:
    os.system("title Canvas AI Plugin Setup")
    print("=" * 64 + "\n Canvas AI Plugin: gives Claude / ChatGPT your Canvas + Gradescope\n" + "=" * 64 + "\n")
    uv = find_uv()
    if not uv:
        print("Installing uv, a small Python installer from astral.sh ...")
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                        "irm https://astral.sh/uv/install.ps1 | iex"])
        uv = find_uv()
        if not uv:
            raise SystemExit("Could not install uv. Check your internet connection and run Setup again.")
    print(f"Setting up Python in {VENV} ...")
    if not PY.exists():  # reuse an existing environment (it may be in use by Claude Desktop or ChatGPT)
        run([uv, "venv", "--quiet", "--python", "3.12", str(VENV)])
    src = bundled_source()
    work = APPDIR / "src"  # build outside the temporary bundle folder
    shutil.rmtree(work, ignore_errors=True)
    shutil.copytree(src, work, ignore=shutil.ignore_patterns("__pycache__", "build", "*.egg-info"))
    run([uv, "pip", "install", "--quiet", "--python", str(PY), "--reinstall-package", "canvas-mcp", str(work)])
    print()
    return subprocess.call([str(PY), "-m", "canvas_mcp", "install"])


if __name__ == "__main__":
    try:
        rc = main()
    except SystemExit as e:
        print(f"\n{e}" if e.code and not isinstance(e.code, int) else "")
        rc = 1
    except Exception as e:  # noqa: BLE001
        print(f"\nSetup failed: {e}")
        rc = 1
    if rc:
        print("\nSetup did not finish. Read the messages above, then run Setup again.")
    try:
        input("\nPress Enter to close. ")
    except EOFError:
        pass
    sys.exit(rc)
