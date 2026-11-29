#!/bin/zsh
set -e
URL="http://127.0.0.1:18765"
PY="$HOME/.local/share/rheometer/peers-venv/bin/python"
SCRIPT_DIR="${0:A:h}"
BOARD="$SCRIPT_DIR/board.py"
LOG_DIR="$HOME/.local/share/rheometer/peers-logs"
mkdir -p "$LOG_DIR"

board_ready() {
  local body
  body=$(curl -fsS --max-time 1 "$URL/api/health" 2>/dev/null) || return 1
  [[ "$body" == *'"workbench-peers-board"'* ]]
}

if ! board_ready; then
  nohup "$PY" "$BOARD" >"$LOG_DIR/board.log" 2>&1 </dev/null &
  ready=0
  for _ in {1..20}; do
    if board_ready; then
      ready=1
      break
    fi
    sleep 0.15
  done
  if (( ! ready )); then
    print -u2 "协作看板启动超时，$URL 未返回看板标识。请查看日志 $LOG_DIR/board.log"
    exit 1
  fi
fi

if [ -d "/Applications/Google Chrome.app" ]; then
  open -na "Google Chrome" --args "--app=$URL" "--window-size=480,760"
else
  open "$URL"
fi
