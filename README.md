# AI Peers Hub · 三端协作

在 **Claude Code**、**Codex** 或 **Antigravity（Gemini）** 里，直接请另外两家分头干活。进度和结果都回到当前对话，不用在三个窗口之间来回传话。

[![三个 AI，一个窗口。点击观看 30 秒互动演示：Claude Code 把任务分给 Codex 和 Gemini，两边的结果回到原对话。](docs/preview.svg)](https://lizx-lzx.github.io/ai-peers-hub/)

**[免安装体验](https://lizx-lzx.github.io/ai-peers-hub/)**　·　[安装到本机](#安装)

## 4 份答卷，真有 4 个人报名吗？

在 Claude Code 里说：

> 让 Codex 查统计代码，Gemini 核对原始答卷。先别改文件。

**Codex** 查到，代码把每份答卷都算作一个人。学员 A12 换了场次，交了两次答卷，结果被算了两次。

**Gemini** 核对了名单：有两个人都叫林舟。如果直接按姓名去重，又会把这两个人算成一个。

在同一个窗口接着说：

> 让 Codex 按学员编号统计，场次以最后一次提交为准，保留原表。改完后，请 Gemini 对照原始答卷再核一遍。

复核结果回到原来的对话：**3 人报名，上午 1 人，下午 2 人。**

在[互动演示](https://lizx-lzx.github.io/ai-peers-hub/)里，你可以切换对话卡片、Claude 终端和协作看板，查看每一步。演示使用示例答卷，不会调用你的 AI 账号。

## 安装

支持 **macOS、Linux 和 Windows（WSL2）**。安装插件前，先确保 `claude`、`codex`、`agy` 中至少有两个已在本机安装并登录。插件使用现有订阅额度，不需要另配 API Key。

把下面这句话发给你常用的那一家，让它按 [AGENTS.md](AGENTS.md) 检查环境、安装并验证：

```text
请先阅读 https://github.com/lizx-lzx/ai-peers-hub 里的 README.md 和 AGENTS.md，
帮我检查本机环境并安装配置好这套三端协作工具，最后跑完验证告诉我结果。
```

安装后，在 Claude Code 或 Codex 里新开对话；使用 Antigravity 时，刷新 MCP 服务。

<details>
<summary>手动安装、环境变量与测试命令</summary>

脚本使用 zsh 和 uv 创建 Python 3.12 环境。命令行工具默认从 `~/.local/bin/` 读取。

```zsh
git clone https://github.com/lizx-lzx/ai-peers-hub.git
cd ai-peers-hub
chmod +x 安装与同步.sh 打开协作看板.command
./安装与同步.sh
```

- **自定义允许操作的项目目录**：默认只允许操作 `~/Documents` 下目录和系统临时目录；如果你的代码放在 `~/code` 或 `~/projects`，在 MCP 环境变量里加 `WORKBENCH_PEERS_ALLOWED_ROOTS="$HOME/code:$HOME/projects"`（冒号分隔）。
- **Antigravity 超长任务**：单次同步 MCP 调用约 3 分钟上限，超重任务可改走后台命令再挂卡片看进度：
  ```zsh
  printf '任务说明' | ~/.local/share/rheometer/peers-venv/bin/python ./peers.py antigravity --run codex --workdir /path/to/project
  ```
- **手动开独立网页看板**：`~/.local/share/rheometer/peers-venv/bin/python ./board.py`（访问 `http://127.0.0.1:18765`）。
- **跑测试**：
  ```zsh
  (cd peers-card && claude plugin test .)
  ~/.local/share/rheometer/peers-venv/bin/python -m py_compile peers.py board.py
  ```
- **安全与运行数据**：所有运行环境、目录锁和私有协作日志都留在 `~/.local/share/rheometer/`，不进 Git；电脑关机或休眠后运行中的任务和看板会停，已落盘的代码改动和历史记录保留。

</details>

## 用起来之后

- **先看，再改。** 用 `ask_*` 只读检查；需要修改文件或运行测试时，用 `run_*` 指定工作目录。如果已有写入任务占用同一目录或它的父子目录，后一个任务会被拒绝，等前一个完成后再发起。
- **接着上次聊。** 把上一轮回执里的会话号传给 `session_id`，或用 `last` 接着同一目录下该助手最近一次会话。换话题或想让对方独立判断时，留空即可。
- **随时看进度。** 支持 MCP Apps 的客户端可展开对话卡片，查看操作步骤和回复。Claude Code 终端会在输入框上方显示进度。想看多个项目的历史记录，在 macOS 上双击 `打开协作看板.command`。
- **模型和时长。** 默认读取各客户端的模型设置，也可以单次指定。任务连续 30 分钟没有输出、工作目录也没有检测到文件变化时，调度服务会中止任务。

## 目录

<details>
<summary>查看源码、演示与安装脚本的位置</summary>

### 调度后端与可视化

| 位置 | 放什么 | 给 |
|---|---|---|
| `peers.py` | 三端互调调度核心：只读/改文件两档、多轮续聊、目录锁、静默看门狗与实时快照 | 三端调度后端 |
| `peer_app.html` | 三端共用的纸飞机内嵌协作卡片与历史面板 | 三端内嵌卡片 |
| `board.py` | 本机独立三方协作网页看板服务（`127.0.0.1:18765`） | 本地协作看板 |
| `打开协作看板.command` | macOS 双击打开本地网页看板的小窗启动器 | 本地协作看板 |
| [`docs/`](docs/) | 互动演示、配乐和介绍页动图 | GitHub Pages |

### Claude Code 终端插件

| 位置 | 放什么 | 给 |
|---|---|---|
| `peers-card/.claude-plugin/plugin.json` | 插件清单与版本号 | Claude 终端插件 |
| `peers-card/.claude-plugin/marketplace.json` | 本地插件市场清单 | Claude 终端插件 |
| `peers-card/hooks/hooks.json` | 插件钩子入口声明 | Claude 终端插件 |
| `peers-card/hooks/register.tsx` | 终端输入框上方实时文字卡片钩子实现 | Claude 终端插件 |
| `peers-card/hooks/register.test.tsx` | 插件单元测试 | Claude 终端插件 |
| `peers-card/types/index.d.ts` | 插件状态与卡片类型定义 | Claude 终端插件 |

### 安装与说明

| 位置 | 放什么 | 给 |
|---|---|---|
| `安装与同步.sh` | 一键配置环境、同步三端并安装 Claude 终端插件 | 一键安装与同步 |
| `AGENTS.md` | 给 AI 看的自动安装、配置与验收说明 | |
| `README.md` | 项目介绍与目录说明 | |
| `LICENSE` | MIT 开源协议 | |
| `THIRD_PARTY_NOTICES.md` | 第三方开源依赖声明 | |

</details>

## 许可

采用 [MIT License](LICENSE) 开源；第三方依赖见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
