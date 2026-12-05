#!/bin/bash
# Canvas AI Plugin installer for Linux (also used by "Install (Mac).command").
# Run:  bash install-linux.sh
cd "$(dirname "$0")" || exit 1
APPDIR="$HOME/.canvas_mcp"
VENV="$APPDIR/venv"
PY="$VENV/bin/python"

fail() { echo; echo "Setup did not finish. Read the messages above, then run the installer again."; read -r -p "Press Enter to close. " _; exit 1; }

echo "================================================================"
echo " Canvas AI Plugin: gives Claude / ChatGPT your Canvas + Gradescope"
echo "================================================================"
echo

UV="$(command -v uv)"
if [ -z "$UV" ]; then
  if [ -x "$HOME/.local/bin/uv" ]; then
    UV="$HOME/.local/bin/uv"
  else
    echo "Installing uv, a small Python installer from astral.sh ..."
    curl -LsSf https://astral.sh/uv/install.sh | sh || fail
    UV="$HOME/.local/bin/uv"
  fi
fi
[ -x "$UV" ] || fail

echo "Setting up Python in $VENV ..."
"$UV" venv --quiet --python 3.12 --allow-existing "$VENV" || fail
"$UV" pip install --quiet --python "$PY" --reinstall-package canvas-mcp ./shared || fail
echo
"$PY" -m canvas_mcp install || fail
echo
read -r -p "Press Enter to close. " _
