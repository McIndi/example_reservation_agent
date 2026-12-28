#!/usr/bin/env bash
# Run the tool and the agent on one machine, no cluster.
#
#   LLM_API_BASE=https://api.openai.com/v1 LLM_MODEL=gpt-4o-mini \
#   LLM_API_KEY=... local/run.sh up
#   local/run.sh test     # drive the tool from the agent image
#   local/run.sh down     # stop and remove containers, network and volume
#
# Works with docker or podman (set ENGINE to pick). Both ports are published
# on 127.0.0.1 only. Bookings live in the named volume reservation-data, which
# `down` deletes. The LLM key is read from the environment and never written
# to a file.
set -euo pipefail

# Git Bash rewrites /data into C:/Program Files/Git/data for native programs.
export MSYS_NO_PATHCONV=1

ENGINE="${ENGINE:-$(command -v docker >/dev/null 2>&1 && echo docker || echo podman)}"
ROOT="$(cd "$(dirname "$0")/.." && { pwd -W 2>/dev/null || pwd; })"
NET=reservation-net
VOL=reservation-data
TOOL_PORT="${TOOL_PORT:-8000}"
AGENT_PORT="${AGENT_PORT:-8080}"

down() {
  "$ENGINE" rm -f reservation-agent reservation-tool >/dev/null 2>&1 || true
  "$ENGINE" network rm "$NET" >/dev/null 2>&1 || true
  "$ENGINE" volume rm "$VOL" >/dev/null 2>&1 || true
}

start_tool() {
  "$ENGINE" run -d --name reservation-tool --network "$NET" \
    --user 1000 --read-only --tmpfs /tmp --cap-drop ALL \
    -v "$VOL":/data -e RESERVATION_DB=/data/reservations.db -e PORT=8000 \
    -p "127.0.0.1:$TOOL_PORT:8000" reservation-tool:local >/dev/null
}

case "${1:-}" in
  up)
    : "${LLM_API_BASE:?set LLM_API_BASE to an OpenAI-compatible URL}"
    : "${LLM_MODEL:?set LLM_MODEL}"
    : "${LLM_API_KEY:?set LLM_API_KEY (any value for a server that ignores it)}"
    "$ENGINE" build -q -t reservation-tool:local "$ROOT/tool"
    "$ENGINE" build -q -t reservation-agent:local "$ROOT/agent"
    "$ENGINE" network create "$NET" >/dev/null
    "$ENGINE" volume create "$VOL" >/dev/null
    # The image runs as uid 1000, so give it the empty volume.
    "$ENGINE" run --rm --user 0 -v "$VOL":/data reservation-tool:local chown 1000:1000 /data
    start_tool
    "$ENGINE" run -d --name reservation-agent --network "$NET" \
      --user 1000 --read-only --tmpfs /tmp --cap-drop ALL \
      -e PORT=8000 -e AGENT_ENDPOINT="http://127.0.0.1:$AGENT_PORT" \
      -e MCP_URL=http://reservation-tool:8000/mcp \
      -e LLM_API_BASE -e LLM_MODEL -e LLM_API_KEY \
      -p "127.0.0.1:$AGENT_PORT:8000" reservation-agent:local >/dev/null
    echo "tool:  http://127.0.0.1:$TOOL_PORT/mcp"
    echo "agent: http://127.0.0.1:$AGENT_PORT/.well-known/agent-card.json"
    ;;
  test)
    "$ENGINE" run --rm --network "$NET" --user 1000 \
      -e MCP_URL=http://reservation-tool:8000/mcp \
      reservation-agent:local python -m src.integrationtest
    ;;
  restart-tool)
    "$ENGINE" rm -f reservation-tool >/dev/null
    start_tool
    ;;
  down)
    down
    ;;
  *)
    echo "usage: $0 up|test|restart-tool|down" >&2
    exit 2
    ;;
esac
