# ai-peers-hub（三端协作）

让本机已登录个人订阅的 **Antigravity（Gemini）**、**Claude Code（Claude）** 与 **Codex（GPT）** 在任意一个主窗口里**零额外 API 费用对称互调协作**，并自带三层实时可视化：**三端内嵌 MCP Apps 纸飞机卡片** + **Claude Code 终端实时卡片插件** + **本机独立网页看板**。

> **让你的 AI 直接帮你装（推荐）**
> 本仓库内置了面向 AI 的接入说明 [AGENTS.md](AGENTS.md)。直接把下面这句话发给你的 Claude Code、Codex 或 Antigravity，它会自动检查本机 CLI 环境、克隆到稳定目录并完成配置与自检：
>
> `请先阅读 https://github.com/lizx-lzx/ai-peers-hub 里的 README.md 和 AGENTS.md，帮我检查本机环境并安装配置好这套三端协作工具，最后跑完验证告诉我结果。`

```mermaid
flowchart LR
    A["任意主窗口<br/>Antigravity / Claude Code / Codex"] -->|"ask_* 只读 / run_* 改文件<br/>可选 session_id 多轮续聊"| B["本机 MCP 调度器<br/>peers.py"]
    B -->|"沿用本机订阅 CLI<br/>零写死版本号"| C["被调度的另外两家 AI"]
    C -->|"流式步骤与正文"| B
    B -->|"正文 + 协作回执"| A
    B --> D["私有快照与台账<br/>~/.local/share/rheometer/"]
    D --> E["三端内嵌卡片 peer_app.html<br/>Claude 终端插件 peers-card<br/>本地网页看板 board.py"]
```

## 核心特性

- **三端对称互调、零 API Key**：每个客户端自动暴露另外两家的 `ask_*`（只读参谋/审查）与 `run_*`（目录内改文件与测试）两档工具，禁止自调与嵌套循环，完全复用各家本机保存的个人订阅登录。
- **不写死模型版本**：不传 `model`/`effort` 时自动读取并跟随三家本机常用主力模型；也支持无版本号系列别名临时切换（Codex `a`/`astra`/`s`/`sol`、Claude `opus`/`sonnet`、Antigravity `neon`/`neon-xhigh`/`flash`），每次返回末尾附真实 `[协作回执]`。
- **多轮续聊与话题隔离（`session_id`）**：同一话题追问或「先只读审查 `ask_*`、再同上下文动手修 `run_*`」时传上一轮回执的 `session_id`（或 `"last"`）即可无缝续聊；换新话题或盲审时留空开干净新会话。内置跨进程会话排他锁、防串目录/串客户端校验、Claude `--system-prompt-snapshot off` 权限切换与损坏台账保护。
- **三层过程可视化**：
  1. **三端内嵌纸飞机卡片（`peer_app.html`）**：标准 MCP Apps（SEP-1865，`ui://workbench-peers/app.html`），收起态可直接在气泡内上下滑动阅读、点击展开全文（限 `60vh`）、折叠真实操作步骤、刷新保留滚动位置、按目标防并行串卡；支持 `watch_peer_card` 多路群聊卡片与 `open_peer_history` 历史面板。纯终端界面自动降级为干净正文与回执。
  2. **Claude Code 终端插件（`peers-card/`）**：通过 Claude Code `AbovePrompt` 钩子在终端输入框上方实时画圆角文字卡片，展示步骤或最新流式正文（`liveText`）、防 `run_*` 异常二次转交、按 `workdir`/`snapshotId`/启动时间防串卡、仅解析末尾真实回执，附完整单元测试。
  3. **本机独立网页看板（`board.py` + `打开协作看板.command`）**：在 `http://127.0.0.1:18765` 集中按项目群聊或时间线查看三端所有实时与历史协作过程。
- **工程可靠性边界**：不限总时长、30 分钟静默看门狗（监控输出 + 后台线程 `workdir` 文件指纹）、`SIGTERM -> 2s -> SIGKILL` 整组子进程回收、父子目录排他锁、JSONL 严格 `\n` 分行防特殊换行符丢记录、有界内存与超长截断提示。

## 目录

项目源码与打包脚本均在本目录；运行环境、目录锁和私有协作日志保存在 `~/.local/share/rheometer/`，不进入 Git。

### 调度后端与可视化

| 位置 | 放什么 | 给 |
|---|---|---|
| `peers.py` | 三方互调 MCP 服务：两档工具、多轮续聊、目录锁、静默看门狗、实时快照与历史日志 | 三端调度后端 |
| `peer_app.html` | 三端共用的 MCP Apps 纸飞机内嵌卡片与历史面板（含滚动保位与展开全文） | 三端内嵌卡片 |
| `board.py` | 本机独立三方协作网页看板服务（`127.0.0.1:18765`） | 本地协作看板 |
| `打开协作看板.command` | macOS 双击启动或打开本地网页看板的小窗启动器 | 本地协作看板 |

### Claude Code 终端插件

| 位置 | 放什么 | 给 |
|---|---|---|
| `peers-card/.claude-plugin/plugin.json` | 插件清单与版本号 | Claude 终端插件 |
| `peers-card/.claude-plugin/marketplace.json` | 本地插件市场 `li-workbench` 清单 | Claude 终端插件 |
| `peers-card/hooks/hooks.json` | 插件钩子入口声明 | Claude 终端插件 |
| `peers-card/hooks/register.tsx` | 终端输入框上方实时文字卡片钩子实现 | Claude 终端插件 |
| `peers-card/hooks/register.test.tsx` | 插件单元测试（防重入、防串卡、回执解析、流式正文） | Claude 终端插件 |
| `peers-card/types/index.d.ts` | 插件状态与卡片类型定义 | Claude 终端插件 |

### 安装与说明

| 位置 | 放什么 | 给 |
|---|---|---|
| `安装与同步.sh` | 一键初始化环境、登记三端 MCP 并更新安装 Claude 终端插件 | 一键安装与同步 |
| `AGENTS.md` | 面向 AI Agent 的自动阅读、安全安装、环境变量与验收指南 | |
| `README.md` | 架构说明、目录骨架、安装与维护说明 | |
| `LICENSE` | MIT 开源协议 | |
| `THIRD_PARTY_NOTICES.md` | 第三方开源依赖声明 | |

## 环境要求与快速安装

- **系统**：macOS / Linux / Windows **WSL2**（`peers.py` 使用 POSIX `fcntl` 排他锁与进程组回收，原生 Windows PowerShell 不直接支持）。
- **依赖**：Python 3.12（建议安装 `uv` 自动建环境）、以及本机已安装并登录的 CLI（`~/.local/bin/claude`、`~/.local/bin/codex`、`~/.local/bin/agy`，按你实际拥有的客户端自动跳过缺失项）。

```zsh
git clone https://github.com/lizx-lzx/ai-peers-hub.git
cd ai-peers-hub
chmod +x 安装与同步.sh 打开协作看板.command
./安装与同步.sh
```

> 默认目录护栏允许操作 `~/Documents` 下项目目录和系统临时目录。如果你的项目放在其他目录（例如 `~/code` 或 `~/projects`），可在启动 MCP 的环境变量里设置 `WORKBENCH_PEERS_ALLOWED_ROOTS="$HOME/code:$HOME/projects"`（冒号分隔）。

## 日常使用与测试

- **多轮续聊**：主控 AI 会自动按回执里的 `session=<id>` 判断——同一话题追问或按审查结论动手改代码时传 `session_id`（或 `"last"`）续聊；换新话题或做独立盲审时留空开新会话。
- **超长后台任务（绕开 Antigravity 约 3 分钟同步 MCP 上限）**：

```zsh
printf '任务说明' | ~/.local/share/rheometer/peers-venv/bin/python ./peers.py antigravity --run codex --workdir /path/to/project
```

- **打开独立网页看板**：双击 `打开协作看板.command`，或在终端运行：

```zsh
~/.local/share/rheometer/peers-venv/bin/python ./board.py
```

- **运行测试**：

```zsh
# Claude 终端插件单元测试
cd peers-card && claude plugin test .

# Python 语法检查
~/.local/share/rheometer/peers-venv/bin/python -m py_compile peers.py board.py
```

## 许可

本项目采用 [MIT License](LICENSE) 开源；第三方依赖声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
