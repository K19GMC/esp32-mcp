#!/usr/bin/env bash
# Create the Python environment for the esp32-mcp server.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

python3 -m venv "$here/.venv"
"$here/.venv/bin/pip" install -q --upgrade pip
"$here/.venv/bin/pip" install -q -r "$here/server/requirements.txt"

echo "Environment ready at $here/.venv"
echo "Run the server:  $here/scripts/run.sh"
echo "List ports:      $here/.venv/bin/python $here/server/esp32_mcp.py --list"
