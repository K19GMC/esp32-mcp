#!/usr/bin/env bash
# Run the server with a simulated ESP32 (no hardware). Prints the pty path;
# set ESP32_MCP_PORT to it, or just let the server auto-detect it.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec "$here/.venv/bin/python" "$here/server/sim.py" "$@"
