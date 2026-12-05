#!/bin/bash
# Canvas AI Plugin installer for macOS. Double-click it (first time: right-click > Open).
cd "$(dirname "$0")" || exit 1
exec /bin/bash ./install-linux.sh
