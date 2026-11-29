#!/usr/bin/env bash
# Run the esp32-mcp MCP server (stdio). Agents launch this; pass --list to
# inspect serial ports instead.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec "$here/.venv/bin/python" "$here/server/esp32_mcp.py" "$@"
