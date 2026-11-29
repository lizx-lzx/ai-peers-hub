#!/bin/zsh
set -euo pipefail

ROOT="${0:A:h}"
VENV="$HOME/.local/share/rheometer/peers-venv"
PY="$VENV/bin/python"
PEERS="$ROOT/peers.py"
PLUGIN_DIR="$ROOT/peers-card"
GEMINI_CFG="$HOME/.gemini/config/mcp_config.json"

echo "=== 1. 检查 Python 3.12 虚拟环境与 MCP 依赖 ==="
if [ ! -x "$PY" ] || ! "$PY" -c "import mcp" >/dev/null 2>&1; then
  if command -v uv >/dev/null 2>&1; then
    uv venv --python 3.12 "$VENV"
    uv pip install --python "$PY" 'mcp==1.30.0'
  else
    echo "错误：未找到 $PY 且系统未安装 uv，无法自动创建环境。" >&2
    exit 1
  fi
fi
echo "OK: $PY"

echo "=== 2. 同步 Antigravity MCP 配置 ==="
mkdir -p "$(dirname "$GEMINI_CFG")"
"$PY" - "$GEMINI_CFG" "$PY" "$PEERS" <<'PY'
import json, sys
from pathlib import Path

cfg_path, py_bin, peers_py = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
data = {}
if cfg_path.exists():
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        data = {}
if not isinstance(data, dict):
    data = {}
servers = data.setdefault("mcpServers", {})
servers["workbench-peers"] = {
    "command": py_bin,
    "args": [peers_py, "antigravity"],
}
tmp = cfg_path.with_suffix(".json.tmp")
tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
tmp.replace(cfg_path)
print("OK:", cfg_path)
PY

echo "=== 3. 同步 Codex MCP 配置 ==="
if [ -x "$HOME/.local/bin/codex" ]; then
  "$HOME/.local/bin/codex" mcp remove workbench-peers >/dev/null 2>&1 || true
  "$HOME/.local/bin/codex" mcp add workbench-peers -- "$PY" "$PEERS" codex
  echo "OK: codex workbench-peers"
else
  echo "跳过：未找到 ~/.local/bin/codex"
fi

echo "=== 4. 同步 Claude Code MCP 与终端卡片插件 ==="
if [ -x "$HOME/.local/bin/claude" ]; then
  "$HOME/.local/bin/claude" mcp remove workbench-peers -s user >/dev/null 2>&1 || true
  "$HOME/.local/bin/claude" mcp add --scope user workbench-peers -- "$PY" "$PEERS" claude
  echo "OK: claude workbench-peers"

  "$HOME/.local/bin/claude" plugin uninstall peers-card@li-workbench >/dev/null 2>&1 || true
  "$HOME/.local/bin/claude" plugin marketplace remove li-workbench >/dev/null 2>&1 || true
  "$HOME/.local/bin/claude" plugin marketplace add "$PLUGIN_DIR"
  "$HOME/.local/bin/claude" plugin install peers-card@li-workbench
  echo "OK: peers-card@li-workbench"
else
  echo "跳过：未找到 ~/.local/bin/claude"
fi

echo ""
echo "全部同步完成。新开 Claude Code / Codex 对话，或在 Antigravity 刷新 MCP 后即生效。"
