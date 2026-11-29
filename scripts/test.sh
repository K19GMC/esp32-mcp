#!/usr/bin/env bash
# End-to-end test: MCP client -> server -> simulated ESP32. No hardware needed.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec "$here/.venv/bin/python" "$here/server/test_mcp_e2e.py"
