#!/usr/bin/env bash
# Start Helm local server (default http://127.0.0.1:8765).
# Usage:
#   ./start.sh                         # 127.0.0.1:8765
#   ./start.sh --port 9000             # custom port
#   ./start.sh --host 0.0.0.0          # expose on LAN (or: ./start.sh --lan)
#   ./start.sh 9000                    # positional port shortcut
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

HOST="${HELM_HOST:-127.0.0.1}"
PORT="${HELM_PORT:-8765}"
OPEN_FLAG=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port|-p)
      PORT="$2"; shift 2 ;;
    --host|-H)
      HOST="$2"; shift 2 ;;
    --lan)
      HOST="0.0.0.0"; shift ;;
    --open|-o)
      OPEN_FLAG="--open"; shift ;;
    --)
      shift; break ;;
    [0-9]*)
      PORT="$1"; shift ;;
    *)
      # Pass through extra flags (e.g. --no-watch, --dry-run, --poll-interval) to python server
      break ;;
  esac
done

PYTHON_BIN="${HELM_PYTHON:-$(command -v python3 || command -v python)}"
if [[ -z "$PYTHON_BIN" ]]; then
  echo "[Helm] 未找到 python3 解释器" >&2
  exit 1
fi

echo "[Helm] 启动中 -> http://${HOST}:${PORT}"
exec "$PYTHON_BIN" "$ROOT_DIR/helm_server.py" --host "$HOST" --port "$PORT" $OPEN_FLAG "$@"
