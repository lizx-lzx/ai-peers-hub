# ai-peers-hub（三端协作）

**别再当三家 AI 之间的人肉复制粘贴员了。**

如果你电脑上同时装着 **Antigravity（Gemini）**、**Claude Code（Claude）** 和 **Codex（GPT）**，平时多半干过这种事：让这家写完方案，自己复制去给另一家挑刺，再复制回来改代码……

**ai-peers-hub** 直接把这三家连成了一个本机小团队：你只管待在最顺手的那个主窗口里发号施令，想让谁审代码、谁改前端、谁查大文件，你的 AI 会自己去喊另外两家干活、看完结果再交回给你——**全程只用你本来就买好的个人订阅，不用额外花一分 API 钱。**

---

### 最省事的装法：让你的 AI 自己来装

不需要你自己一行行敲命令。把下面这句话直接发给你的 **Claude Code**、**Codex** 或 **Antigravity** 就行，它会自己读本仓库里的 [AGENTS.md](AGENTS.md)，检查你电脑的环境并帮你装好：

> `请先阅读 https://github.com/lizx-lzx/ai-peers-hub 里的 README.md 和 AGENTS.md，帮我检查本机环境并安装配置好这套三端协作工具，最后跑完验证告诉我结果。`

---

### 它用起来像什么？

```mermaid
flowchart LR
    U["你坐在任意一家主窗口"] -->|"一句话派活"| A["当前主控 AI"]
    A -->|"喊另外两家一起干"| B["Gemini / Claude / GPT"]
    B -->|"实时步骤 + 回复"| C["纸飞机卡片 · 终端小卡 · 独立网页看板"]
    B -->|"干完交卷 + 会话号"| A
    A -->|"核对完直接给你结果"| U
```

- **随手分工，各干拿手活**：在任意一家主窗口里都能直接喊另外两家——比如让 Gemini 顺思路、派 GPT 去审代码和改后端、让 Claude 抠界面细节，谁擅长什么就派给谁。
- **不花额外 API 钱，也不用操心换模型**：直接复用你三家本机的个人订阅登录；你在客户端里平时用什么模型，它就自动跟着走，以后官方发新模型也不用改代码。
- **同个话题接着聊，换题不串味**：刚才让 GPT 挑出了 3 个毛病，下一句直接说“就按你刚说的改吧”，它会自动接着上一轮上下文往下干；换个新问题或要盲测时，自动开一间干净的新房间，互相不干扰。
- **干活过程看得见，不再干等黑盒**：
  - **聊天窗内嵌纸飞机卡片**：对方在看哪个文件、跑什么命令、回复了什么，像发微信/Telegram 气泡一样直接显示在对话里，收起时就能上下滑着看，点一下还能展开全文；
  - **Claude Code 终端小卡片**：用命令行版 Claude Code 时，输入框上方会实时浮出一张圆角小卡显示进度；
  - **本机独立网页看板**：双击 `打开协作看板.command`，开个小窗把三家所有正在跑和历史协作记录一网打尽。
- **靠谱不乱套**：支持「只看不改」和「进目录动手改」两档权限；改同一个项目会自动排队不打架；不怕长任务超时断掉（只要还在干活就不会被误杀，卡死 30 分钟没动静才会自动收掉）。

---

### 适合什么电脑？

- **macOS / Linux**：直接跑。
- **Windows**：压缩包和仓库都可以正常解压看代码；要在 Windows 上实际运行，放进 **WSL2** 里装就行（原生 PowerShell 暂不支持）。
- **前置条件**：本机至少已经安装并登录了 `claude`、`codex`、`agy` 中的任意两家（少装一家也没事，脚本会自动跳过没装的那家）。

<details>
<summary>给想自己动手装的开发者：手动安装、环境变量与测试命令</summary>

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
  cd peers-card && claude plugin test .
  ~/.local/share/rheometer/peers-venv/bin/python -m py_compile peers.py board.py
  ```
- **安全与运行数据**：所有运行环境、目录锁和私有协作日志都留在 `~/.local/share/rheometer/`，不进 Git；电脑关机或休眠后运行中的任务和看板会停，已落盘的代码改动和历史记录保留。

</details>

## 目录

项目源码与脚本均在本目录，方便人工浏览或接入工作台骨架视图。

### 调度后端与可视化

| 位置 | 放什么 | 给 |
|---|---|---|
| `peers.py` | 三端互调调度核心：只读/改文件两档、多轮续聊、目录锁、静默看门狗与实时快照 | 三端调度后端 |
| `peer_app.html` | 三端共用的纸飞机内嵌协作卡片与历史面板 | 三端内嵌卡片 |
| `board.py` | 本机独立三方协作网页看板服务（`127.0.0.1:18765`） | 本地协作看板 |
| `打开协作看板.command` | macOS 双击打开本地网页看板的小窗启动器 | 本地协作看板 |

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

## 许可

采用 [MIT License](LICENSE) 开源；第三方依赖见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
