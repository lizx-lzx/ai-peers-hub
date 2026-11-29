# Agent Onboarding Guide (ai-peers-hub)

If a user pointed you at this repository (`https://github.com/lizx-lzx/ai-peers-hub`) and asked you to understand, install, or verify it on their machine, follow this guide directly.

## 1. What This Repo Provides

`ai-peers-hub` connects locally authenticated **Antigravity (`agy`)**, **Claude Code (`claude`)**, and **Codex (`codex`)** CLIs via a single local stdio MCP server (`workbench-peers` -> `peers.py`) using only the user's existing personal subscriptions (no API keys required):

- **Symmetric 3-way delegation**: Each host only sees the *other* two peers (`ask_*` read-only review/consultation, `run_*` sandboxed edits & tests inside `workdir`).
- **Multi-turn session resume (`session_id`)**: Pass the previous `[协作回执]` `session=<id>` (or `"last"`) when continuing the same topic; leave empty for a clean new session.
- **3 visualization layers sharing `~/.local/share/rheometer/peers-logs/`**:
  1. `peer_app.html`: Inline MCP Apps (SEP-1865) Telegram-style cards for GUI clients (`ui://workbench-peers/app.html`).
  2. `peers-card/`: Native Claude Code terminal `AbovePrompt` card plugin (`v0.3.0`).
  3. `board.py` + `打开协作看板.command`: Standalone local web board (`http://127.0.0.1:18765`).

## 2. Environment Prerequisites (Check Before Installing)

1. **OS**: macOS, Linux, or Windows **WSL2**. Do **not** attempt to run `peers.py` in native Windows PowerShell (`peers.py` uses POSIX `fcntl.flock` and `os.killpg`).
2. **Installed CLIs**: Check which of `~/.local/bin/claude`, `~/.local/bin/codex`, `~/.local/bin/agy` exist and are already signed in. At least 2 CLIs are needed for cross-peer collaboration.
3. **Python 3.12 + `uv`**: `安装与同步.sh` automatically creates `~/.local/share/rheometer/peers-venv` with `mcp==1.30.0` if `uv` is available.

## 3. Safe Installation Steps

1. Clone or keep this repo at a stable local path (do not clone into `/tmp`, because MCP configs point to `<repo>/peers.py`).
2. Run the idempotent sync script:
   ```zsh
   chmod +x ./安装与同步.sh ./打开协作看板.command
   ./安装与同步.sh
   ```
   This registers `workbench-peers` in Antigravity (`~/.gemini/config/mcp_config.json`, preserving all other existing MCP servers), Codex (`codex mcp add`), and Claude Code (`claude mcp add --scope user`), and installs `peers-card@li-workbench` for Claude Code terminal users.
3. **Custom project root**: By default `peers.py` restricts `workdir` to `~/Documents` and system temp dirs. If the user keeps repositories elsewhere (e.g. `~/code` or `~/projects`), set `WORKBENCH_PEERS_ALLOWED_ROOTS="$HOME/code:$HOME/projects"` in their MCP server `env` block.
4. Ask the user to start a new chat in Claude Code / Codex (or refresh MCP servers in Antigravity).

## 4. Verification Commands

Run these after installation or code edits:

```zsh
# Syntax check
~/.local/share/rheometer/peers-venv/bin/python -m py_compile peers.py board.py

# Claude terminal plugin tests (expects 7/7 pass)
(cd peers-card && ~/.local/bin/claude plugin test .)
```

## 5. Collaboration Conventions

- **Code review / edge-case audit**: Prefer delegating code review, concurrency checks, and diff audits to **Codex (`ask_codex`)** with `workdir` pointing to the target project (if already inside Codex, delegate to `ask_claude` or `ask_antigravity` instead).
- **Topic continuity**: Reuse `session_id` from the prior receipt when following up or fixing issues found in the previous review; omit `session_id` for unrelated topics or blind reviews.
- **Long tasks in Antigravity (>3 min)**: Synchronous MCP calls in Antigravity time out around 3 minutes; launch heavy tasks via background shell (`peers.py antigravity --run <target> --workdir <dir>`) and call `watch_peer_card` to display live progress inline.
