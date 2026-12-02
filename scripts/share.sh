#!/usr/bin/env bash
# Share the ESP32 plugged into THIS computer with an agent running elsewhere.
#
#   ./scripts/share.sh              # random private URL, no token
#   ./scripts/share.sh --token      # also require Authorization: Bearer <token>
#
# Starts the MCP server on 127.0.0.1 and a Cloudflare quick tunnel, then prints
# the public https://<random>.trycloudflare.com/<random-path> URL to paste into
# the agent. Ctrl-C stops both. Nothing is installed.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
http_port="${ESP32_MCP_HTTP_PORT:-8765}"
use_token=0
if [ "${1:-}" = "--token" ]; then use_token=1; fi

cf="${CLOUDFLARED:-}"
if [ -z "$cf" ]; then
  cf="$(command -v cloudflared || true)"
fi
if [ -z "$cf" ] || [ ! -x "$cf" ]; then
  cat >&2 <<'EOF'
cloudflared is not installed. Pick one:

  macOS:   brew install cloudflared
  Linux:   mkdir -p ~/.local/bin && curl -L -o ~/.local/bin/cloudflared \
             https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 \
             && chmod +x ~/.local/bin/cloudflared
  Windows: winget install --id Cloudflare.cloudflared

(arm64 Linux: use cloudflared-linux-arm64 instead of -amd64.)
Then run this script again.
EOF
  exit 1
fi

# A random path is the default credential: the URL is useless without it.
path="/mcp-$(python3 -c 'import secrets;print(secrets.token_hex(12))')"
token_args=()
if [ "$use_token" = 1 ]; then
  token_file="$here/.esp32-token"
  if [ ! -f "$token_file" ]; then
    python3 -c 'import secrets;print(secrets.token_urlsafe(24))' > "$token_file"
    chmod 600 "$token_file"
  fi
  token="$(cat "$token_file")"
  token_args=(--token "$token")
fi

log="$(mktemp -t esp32-mcp-share.XXXXXX.log)"
cleanup() {
  [ -n "${srv_pid:-}" ] && kill "$srv_pid" 2>/dev/null || true
  [ -n "${cf_pid:-}" ] && kill "$cf_pid" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

"$here/scripts/run.sh" --transport streamable-http \
  --http-port "$http_port" --path "$path" ${token_args[@]+"${token_args[@]}"} > "$log" 2>&1 &
srv_pid=$!

for _ in $(seq 1 60); do
  if ! kill -0 "$srv_pid" 2>/dev/null; then
    echo "The server exited. Log:" >&2
    tail -20 "$log" >&2
    exit 1
  fi
  code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$http_port$path" || true)"
  if [ "$code" = "401" ] || [ "$code" = "406" ] || [ "$code" = "400" ]; then break; fi
  sleep 0.25
done

"$cf" tunnel --url "http://127.0.0.1:$http_port" --no-autoupdate > "$log.cf" 2>&1 &
cf_pid=$!

url=""
for _ in $(seq 1 45); do
  url="$(grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' "$log.cf" | head -1 || true)"
  [ -n "$url" ] && break
  sleep 1
done
if [ -z "$url" ]; then
  echo "The tunnel did not come up. Log:" >&2
  tail -20 "$log.cf" >&2
  exit 1
fi

echo
echo "esp32-mcp is reachable from any agent with internet access:"
echo
echo "  URL:     $url$path"
if [ "$use_token" = 1 ]; then
  echo "  Header:  Authorization: Bearer $token"
fi
echo
echo "Paste that URL (and header) to the agent, or add it as a remote MCP"
echo "server with transport \"http\". Keep this window open; Ctrl-C stops it."
echo
wait "$srv_pid"
