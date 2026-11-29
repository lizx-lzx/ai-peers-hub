"""Standalone local visual collaboration board for Antigravity, Claude Code, and Codex.

Reads the exact same live snapshots and rolling history written by peers.py
(~/.local/share/rheometer/peers-logs/) and serves a compact Telegram-style
work-process web page on 127.0.0.1:18765 for 2-AI and 3-AI collaboration.
"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import sys
import urllib.parse

PORT = 18765
HOST = "127.0.0.1"
PEERS_PATH = Path(__file__).with_name("peers.py")


def _load_peers_module():
    spec = importlib.util.spec_from_file_location("workbench_peers_mod", PEERS_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PEERS = _load_peers_module()


def _project_group_key(workdir: str) -> tuple[str, str]:
    raw = (workdir or "").strip()
    if not raw:
        return ("__text__", "纯文字协作（无项目目录）")
    p = PEERS._canonical_path(Path(raw))
    # Group sibling subdirs like proj/backend & proj/frontend under proj when they share a common parent inside allowed roots.
    parts = p.parts
    if len(parts) >= 2 and p.name.lower() in {
        "backend", "frontend", "server", "client", "web", "app", "api", "ui", "src", "docs", "tests",
    }:
        parent = p.parent
        docs = PEERS._canonical_path(Path.home() / "Documents")
        if parent != docs and parent != Path("/"):
            return (str(parent), parent.name or str(parent))
    return (str(p), p.name or str(p))


def build_state(limit: int = 80) -> dict:
    # Single source of truth: reuse peers.py history reconciliation & live snapshots.
    history = PEERS._load_history(limit, include_live_only=True)

    running_count = sum(1 for it in history if it.get("status") == "running")

    # Build project-grouped threads (newest-active thread first; turns inside thread oldest -> newest).
    groups: dict[str, dict] = {}
    order: list[str] = []
    for it in history:
        key, label = _project_group_key(str(it.get("workdir") or ""))
        if key not in groups:
            groups[key] = {
                "key": key,
                "label": label,
                "workdir": "" if key == "__text__" else key,
                "items": [],
            }
            order.append(key)
        groups[key]["items"].append(it)

    threads = []
    for key in order:
        g = groups[key]
        # history was newest-first; reverse preserves exact chronological order even within the same second.
        g["items"].reverse()
        g["runningCount"] = sum(1 for x in g["items"] if x.get("status") == "running")
        threads.append(g)

    # Put any thread with active running tasks at the very top.
    threads.sort(key=lambda t: (0 if t["runningCount"] > 0 else 1))

    return {
        "runningCount": running_count,
        "totalCount": len(history),
        "threads": threads,
        "items": history,
    }


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>三方 AI 协作过程看板</title>
<style>
  :root {
    --bg: #f6f7f9;
    --surface: #ffffff;
    --surface-2: #f1f3f6;
    --border: rgba(15, 23, 42, 0.12);
    --border-soft: rgba(15, 23, 42, 0.08);
    --text: #181c22;
    --muted: #64748b;
    --subtle: #94a3b8;
    --blue: #2563eb;
    --blue-bg: rgba(37, 99, 235, 0.08);
    --blue-bd: rgba(37, 99, 235, 0.24);
    --green: #0f7b4f;
    --amber: #b45309;
    --amber-bd: rgba(180, 83, 9, 0.35);
    --red: #dc2626;
    --red-bd: rgba(220, 38, 38, 0.35);
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #111318;
      --surface: #181b22;
      --surface-2: #1f242e;
      --border: rgba(255, 255, 255, 0.12);
      --border-soft: rgba(255, 255, 255, 0.08);
      --text: #eef1f6;
      --muted: #98a2b3;
      --subtle: #667085;
      --blue: #60a5fa;
      --blue-bg: rgba(96, 165, 250, 0.13);
      --blue-bd: rgba(96, 165, 250, 0.28);
      --green: #34d399;
      --amber: #fbbf24;
      --amber-bd: rgba(251, 191, 36, 0.35);
      --red: #f87171;
      --red-bd: rgba(248, 113, 113, 0.35);
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "SF Pro Text", sans-serif;
    font-size: 13px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }
  .page {
    max-width: 720px;
    margin: 0 auto;
    padding: 14px 14px 28px;
  }
  .topbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
    margin-bottom: 10px;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .brand h1 {
    margin: 0;
    font-size: 15px;
    font-weight: 650;
  }
  .sync-pill {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--muted);
  }
  .sync-pill.live {
    color: var(--blue);
    border-color: var(--blue-bd);
    background: var(--blue-bg);
    font-weight: 600;
  }
  .dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: currentColor;
  }
  .pulse { animation: pulse 1.3s ease-in-out infinite; }
  @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.3; } }

  .controls {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: wrap;
    margin-bottom: 12px;
  }
  .seg, .filters {
    display: flex;
    gap: 4px;
    flex-wrap: wrap;
  }
  .btn {
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--muted);
    font-size: 11.5px;
    padding: 3px 9px;
    border-radius: 999px;
    cursor: pointer;
  }
  .btn:hover { color: var(--text); }
  .btn.active {
    background: var(--blue-bg);
    border-color: var(--blue-bd);
    color: var(--blue);
    font-weight: 600;
  }

  .feed { display: flex; flex-direction: column; gap: 12px; }

  .tg-card {
    border: 1px solid var(--border);
    border-radius: 13px;
    background: var(--surface);
    overflow: hidden;
  }
  .card-head {
    padding: 8px 13px;
    border-bottom: 1px solid var(--border-soft);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    font-size: 12px;
  }
  .card-title, .head-right {
    display: flex;
    align-items: center;
    gap: 6px;
    font-weight: 500;
    flex-wrap: wrap;
  }
  .muted { color: var(--muted); font-weight: 400; }
  .mode-pill, .inline-write {
    padding: 1px 7px;
    border-radius: 999px;
    font-size: 10.5px;
    font-weight: 500;
    border: 1px solid var(--amber-bd);
    color: var(--amber);
    background: var(--surface-2);
  }
  .live-badge { font-size: 11px; color: var(--blue); font-weight: 600; }
  .card-body {
    padding: 11px 13px;
    background: var(--surface-2);
    display: flex;
    flex-direction: column;
    gap: 9px;
  }
  .thread-scroll { max-height: 460px; overflow-y: auto; }
  .pair-block { display: flex; flex-direction: column; gap: 8px; }
  .turn-sep {
    text-align: center;
    font-size: 10.5px;
    color: var(--subtle);
    padding: 2px 0;
  }
  .parallel-sep { height: 1px; background: var(--border-soft); margin: 2px 0; }
  .row { display: flex; align-items: flex-end; gap: 7px; }
  .row-out { justify-content: flex-end; }
  .row-in { justify-content: flex-start; }

  .avatar {
    width: 24px;
    height: 24px;
    border-radius: 50%;
    flex-shrink: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 11px;
    font-weight: 700;
    border: 1px solid var(--border);
    background: var(--surface);
  }
  .peer-codex { color: var(--green); }
  .peer-claude { color: var(--amber); }
  .peer-antigravity { color: var(--blue); }
  .sender-out { color: var(--blue); }
  .sender-name {
    font-size: 11.5px;
    font-weight: 600;
    margin-bottom: 2px;
    display: flex;
    align-items: center;
    gap: 5px;
  }

  .bubble {
    max-width: 86%;
    padding: 7px 11px 6px;
    border: 1px solid var(--border);
  }
  .bubble-out {
    border-radius: 14px 14px 4px 14px;
    background: var(--blue-bg);
    border-color: var(--blue-bd);
  }
  .bubble-in {
    border-radius: 14px 14px 14px 4px;
    background: var(--surface);
  }
  .bubble-err { border-color: var(--red-bd); }
  .msg-text { white-space: pre-wrap; word-break: break-word; font-size: 12.5px; line-height: 1.5; }
  .clamp-2 {
    max-height: 40px;
    overflow-y: auto;
    padding-right: 4px;
    scrollbar-width: thin;
  }
  .clamp-3 {
    max-height: 60px;
    overflow-y: auto;
    padding-right: 4px;
    scrollbar-width: thin;
  }
  .proc-bar {
    margin-bottom: 5px;
    padding-bottom: 5px;
    border-bottom: 1px dashed var(--border-soft);
  }
  .live-reply {
    white-space: pre-wrap;
    word-break: break-word;
    font-size: 12.5px;
    max-height: 68px;
    overflow-y: auto;
    overscroll-behavior: contain;
    margin-top: 3px;
    scrollbar-width: thin;
  }
  .trace-list { display: flex; flex-direction: column; gap: 2px; }
  .step-line {
    font-size: 12px;
    line-height: 1.45;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .expanded-scroll { max-height: 220px; overflow-y: auto; padding-right: 2px; scrollbar-width: thin; }
  .msg-text.expanded-scroll { max-height: 60vh; overflow-y: auto; padding-right: 0; }
  .expanded-scroll .step-line { white-space: normal; word-break: break-word; }
  .clamp-2::-webkit-scrollbar,
  .clamp-3::-webkit-scrollbar,
  .live-reply::-webkit-scrollbar,
  .expanded-scroll::-webkit-scrollbar,
  .thread-scroll::-webkit-scrollbar { width: 4px; }
  .clamp-2::-webkit-scrollbar-thumb,
  .clamp-3::-webkit-scrollbar-thumb,
  .live-reply::-webkit-scrollbar-thumb,
  .expanded-scroll::-webkit-scrollbar-thumb,
  .thread-scroll::-webkit-scrollbar-thumb {
    background: rgba(128,128,128,0.34);
    border-radius: 999px;
  }
  .clamp-2::-webkit-scrollbar-track,
  .clamp-3::-webkit-scrollbar-track,
  .live-reply::-webkit-scrollbar-track,
  .expanded-scroll::-webkit-scrollbar-track,
  .thread-scroll::-webkit-scrollbar-track { background: transparent; }
  .error-text { color: var(--red); margin-top: 4px; }
  .bad-label { color: var(--red); font-weight: 500; }
  .toggle-btn {
    border: none;
    background: none;
    padding: 0;
    color: var(--blue);
    font-size: 11px;
    cursor: pointer;
  }
  .toggle-btn:hover { text-decoration: underline; }
  .bubble-foot {
    margin-top: 5px;
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 8px;
    font-size: 10.5px;
    color: var(--subtle);
  }
  .foot-between { justify-content: space-between; }
  .sent-check { color: var(--blue); font-weight: 500; }
  .checks { color: var(--green); font-weight: 500; }
  .phase-row {
    display: flex;
    align-items: center;
    gap: 6px;
    font-size: 11.5px;
    font-weight: 500;
    color: var(--blue);
    margin-bottom: 4px;
  }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; }
  .typing-dots { display: inline-flex; gap: 3px; align-items: center; }
  .typing-dots i {
    width: 4px; height: 4px; border-radius: 50%; background: currentColor; display: inline-block;
    animation: bounce 1.2s infinite ease-in-out;
  }
  .typing-dots i:nth-child(2) { animation-delay: 0.2s; }
  .typing-dots i:nth-child(3) { animation-delay: 0.4s; }
  @keyframes bounce { 0%, 80%, 100% { opacity: 0.25; transform: translateY(0); } 40% { opacity: 1; transform: translateY(-2px); } }
  .stream-box { display: flex; flex-direction: column; gap: 2px; max-height: 60px; overflow-y: auto; }
  .stream-hint { font-size: 12px; color: var(--muted); }
  .cursor { display: inline-block; margin-left: 2px; animation: blink 0.9s step-end infinite; }
  @keyframes blink { 50% { opacity: 0; } }
  .empty { padding: 28px; text-align: center; color: var(--muted); }
</style>
</head>
<body>
<div class="page">
  <div class="topbar">
    <div class="brand">
      <h1>三方 AI 协作过程</h1>
      <span id="sync-pill" class="sync-pill"><span class="dot"></span><span>三端实时同步</span></span>
    </div>
    <span class="muted" style="font-size:11.5px;">Antigravity · Claude Code · Codex</span>
  </div>

  <div class="controls">
    <div class="seg" id="view-seg">
      <button class="btn active" data-view="threads">按项目群聊</button>
      <button class="btn" data-view="timeline">全部时间线</button>
    </div>
    <div class="filters" id="filter-bar">
      <button class="btn active" data-filter="all">全部</button>
      <button class="btn" data-filter="running">进行中</button>
      <button class="btn" data-filter="run">改文件</button>
      <button class="btn" data-filter="codex">GPT</button>
      <button class="btn" data-filter="claude">Claude</button>
      <button class="btn" data-filter="antigravity">Gemini</button>
    </div>
  </div>

  <div id="feed" class="feed"><div class="empty">正在加载协作记录…</div></div>
</div>

<script>
const SHORT = { antigravity: "Gemini", codex: "GPT", claude: "Claude", cli: "终端" };
const AVATAR = { antigravity: "G", codex: "O", claude: "C" };

let viewMode = "threads";
let filterMode = "all";
let lastState = null;
const expandedSent = new Set();
const expandedTrace = new Set();
const expandedThreads = new Set();

function esc(s) {
  return String(s || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function shortPath(p) {
  if (!p) return "";
  const clean = p.replace(/\/+$/, "");
  const parts = clean.split("/");
  return parts.length >= 2 ? `${parts[parts.length - 2]}/${parts[parts.length - 1]}` : clean;
}

function fmtClock(iso) {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  } catch { return ""; }
}

function parseMs(iso) {
  if (!iso) return 0;
  const t = Date.parse(iso);
  return Number.isNaN(t) ? 0 : t;
}

function matchFilter(it) {
  if (filterMode === "all") return true;
  if (filterMode === "running") return it.status === "running";
  if (filterMode === "run") return it.mode === "run";
  return it.target === filterMode || it.host === filterMode;
}

function selectCompact(items) {
  const running = items.filter((it) => it.status === "running");
  if (running.length > 0) return running;
  if (items.length <= 1) return items;
  const last = items[items.length - 1];
  const prev = items[items.length - 2];
  const prevEnd = parseMs(prev.finishedAt);
  const lastStart = parseMs(last.startedAt);
  const parallelPair =
    prev.target !== last.target &&
    prevEnd > 0 &&
    lastStart > 0 &&
    lastStart <= prevEnd + 5000;
  return parallelPair ? [prev, last] : [last];
}

function renderTurnPair(it, opts) {
  const key = esc(opts.key);
  const hostKey = (it.host || "antigravity").toLowerCase();
  const targetKey = (it.target || "").toLowerCase();
  const hostName = SHORT[hostKey] || it.host || "主控";
  const targetName = SHORT[targetKey] || it.target || "协作者";
  const avatar = AVATAR[targetKey] || "A";
  const status = it.status || "done";
  const isRunning = status === "running";
  const isBad = status === "error" || status === "canceled" || status === "interrupted";

  const sentText = it.task || "（无任务描述）";
  const sentLong = sentText.length > 52 || sentText.includes("\n");
  const isSentOpen = expandedSent.has(opts.key);
  const footStr = [shortPath(it.workdir), fmtClock(it.startedAt)].filter(Boolean).join(" · ");
  const senderLabel = opts.showTargetInSent ? `${hostName} → ${targetName}` : hostName;

  const steps = (Array.isArray(it.trace) ? it.trace : []).filter((s) =>
    s && !s.startsWith("启动协作者") && !s.startsWith("已接入 ") && !s.includes("整理最终回复") && !s.includes("分析任务与方案")
  );
  const answerText = it.answer || "";
  const liveText = it.liveText || "";
  let procBody = "";
  let procFoot = "";

  if (isRunning) {
    const phase = it.livePhase || "正在思考中…";
    const stepHtml = steps.length > 0
      ? `<div class="stream-box" data-scroll-key="steps-${key}" data-live-scroll>${steps.map((s) => `<div class="step-line">${esc(s)}</div>`).join("")}</div>`
      : "";
    const textHtml = liveText
      ? `<div class="live-reply" data-scroll-key="live-${key}" data-live-scroll>${esc(liveText)}<span class="cursor">▍</span></div>`
      : (!stepHtml ? `<div class="stream-hint">已送达，等待回复…</div>` : "");
    procBody = `
      <div class="phase-row">
        <span class="typing-dots"><i></i><i></i><i></i></span>
        <span>${esc(phase)}</span>
        ${it.elapsed ? `<span class="mono">${esc(it.elapsed)}</span>` : ""}
      </div>
      ${stepHtml}${textHtml}
    `;
    procFoot = `<div class="bubble-foot"><span>${esc([it.sessionTurn && it.sessionTurn > 1 ? `续聊第${it.sessionTurn}轮` : "", it.model || ""].filter(Boolean).join(" · "))}</span></div>`;
  } else if (isBad) {
    const statusLabel = status === "canceled" ? "已取消" : status === "interrupted" ? "已中断" : "未完成";
    const isOpen = expandedTrace.has(opts.key);
    const hasMore = steps.length > 0;
    const prevHtml = hasMore && isOpen
      ? `<div class="trace-list expanded-scroll" data-scroll-key="trace-${key}">${steps.map((s) => `<div class="step-line">${esc(s)}</div>`).join("")}</div>`
      : "";
    const errHtml = it.error ? `<div class="msg-text error-text">${esc(it.error)}</div>` : "";
    procBody = `${prevHtml}${errHtml}`;
    procFoot = `
      <div class="bubble-foot ${hasMore ? "foot-between" : ""}">
        ${hasMore ? `<button class="toggle-btn" data-toggle-trace="${esc(opts.key)}">${isOpen ? "收起步骤" : `查看步骤 (${steps.length})`}</button>` : ""}
        <span class="bad-label">${esc([it.sessionTurn && it.sessionTurn > 1 ? `续聊第${it.sessionTurn}轮` : "", statusLabel, it.elapsed || ""].filter(Boolean).join(" · "))}</span>
      </div>
    `;
  } else {
    const isTraceOpen = expandedTrace.has(opts.key);
    const isAnsOpen = expandedSent.has("ans-" + opts.key);
    const traceBar = steps.length > 0
      ? `<div class="proc-bar">
           <button class="toggle-btn" data-toggle-trace="${esc(opts.key)}">${isTraceOpen ? `▾ 收起操作步骤 (${steps.length}步)` : `▸ 干活步骤 (${steps.length}步)：${esc(steps[steps.length - 1])}`}</button>
           ${isTraceOpen ? `<div class="trace-list expanded-scroll" data-scroll-key="trace-${key}" style="margin-top:4px;">${steps.map((s) => `<div class="step-line">${esc(s)}</div>`).join("")}</div>` : ""}
         </div>`
      : "";
    const shownReply = answerText || (steps.length > 0 ? steps[steps.length - 1] : "已完成");
    const ansLong = shownReply.length > 90 || shownReply.split("\n").length > 3;
    const replyHtml = `<div data-scroll-key="answer-${key}" class="msg-text ${ansLong && !isAnsOpen ? "clamp-3" : "expanded-scroll"}">${esc(shownReply)}</div>`;
    const parts = [];
    if (it.sessionTurn && it.sessionTurn > 1) parts.push(`续聊第${it.sessionTurn}轮`);
    if (it.model) parts.push(it.model);
    if (it.effort && it.effort !== "CLI默认") parts.push(it.effort);
    if (it.elapsed) parts.push(it.elapsed);
    procBody = `${traceBar}${replyHtml}`;
    procFoot = `
      <div class="bubble-foot ${ansLong ? "foot-between" : ""}">
        ${ansLong ? `<button class="toggle-btn" data-toggle-sent="${esc("ans-" + opts.key)}">${isAnsOpen ? "收起" : "展开全文"}</button>` : ""}
        <span class="checks">✓✓ ${esc(parts.join(" · "))}</span>
      </div>
    `;
  }

  return `
    ${opts.turnLabel ? `<div class="turn-sep">${esc(opts.turnLabel)}</div>` : ""}
    <div class="pair-block">
      <div class="row row-out">
        <div class="bubble bubble-out">
          <div class="sender-name sender-out">${esc(senderLabel)}${it.mode === "run" && opts.showTargetInSent ? ' <span class="inline-write">改文件</span>' : ""}</div>
          <div data-scroll-key="task-${key}" class="msg-text ${sentLong && !isSentOpen ? "clamp-2" : "expanded-scroll"}">${esc(sentText)}</div>
          <div class="bubble-foot ${sentLong ? "foot-between" : ""}" title="${esc(it.workdir || "")}">
            ${sentLong ? `<button class="toggle-btn" data-toggle-sent="${esc(opts.key)}">${isSentOpen ? "收起" : "展开"}</button>` : ""}
            <span>${footStr ? `${esc(footStr)} ` : ""}<span class="sent-check">✓</span></span>
          </div>
        </div>
      </div>
      <div class="row row-in">
        <div class="avatar peer-${esc(targetKey)}">${esc(avatar)}</div>
        <div class="bubble bubble-in ${isBad ? "bubble-err" : ""}">
          <div class="sender-name peer-${esc(targetKey)}">${esc(targetName)}</div>
          ${procBody}
          ${procFoot}
        </div>
      </div>
    </div>
  `;
}

function renderThreadCard(th) {
  const items = th.items.filter(matchFilter);
  if (items.length === 0) return "";
  const isOpen = expandedThreads.has(th.key);
  const running = items.filter((x) => x.status === "running");
  const visible = isOpen ? items : selectCompact(items);
  const hiddenCount = Math.max(0, items.length - visible.length);
  const multiPeer = visible.length > 1;
  const anyWrite = visible.some((x) => x.mode === "run");

  const peers = new Set();
  items.forEach((x) => {
    if (x.host) peers.add(SHORT[x.host.toLowerCase()] || x.host);
    if (x.target) peers.add(SHORT[x.target.toLowerCase()] || x.target);
  });
  const participants = Array.from(peers).join(" ↔ ");
  const badgeText = running.length >= 2 ? `${running.length} 路并行中` : "执行中";

  const bodyHtml = visible.map((it, idx) => {
    const turnIdx = items.indexOf(it) + 1;
    const turnLabel = isOpen && items.length > 1 ? `第 ${turnIdx} 轮 · ${fmtClock(it.startedAt)}` : "";
    return renderTurnPair(it, {
      key: `th-${th.key}-${it.id || idx}`,
      turnLabel,
      showTargetInSent: multiPeer || peers.size >= 3,
    });
  }).join(multiPeer && !isOpen ? '<div class="parallel-sep"></div>' : "");

  return `
    <div class="tg-card">
      <div class="card-head">
        <div class="card-title">
          <span>${esc(th.label)}</span>
          <span class="muted">· ${esc(participants)}</span>
          ${anyWrite && !multiPeer ? '<span class="mode-pill">改文件</span>' : ""}
        </div>
        <div class="head-right">
          ${hiddenCount > 0 || isOpen
            ? `<button class="toggle-btn" data-toggle-thread="${esc(th.key)}">${isOpen ? "收起历史轮次" : `展开前 ${hiddenCount} 轮对话`}</button>`
            : ""}
          ${running.length > 0 ? `<span class="live-badge">${badgeText}</span>` : ""}
        </div>
      </div>
      <div data-scroll-key="thread-${esc(th.key)}" class="card-body ${isOpen || multiPeer ? "thread-scroll" : ""}">
        ${bodyHtml}
      </div>
    </div>
  `;
}

function renderSingleCard(it, idx) {
  const hostName = SHORT[(it.host || "").toLowerCase()] || it.host || "主控";
  const targetName = SHORT[(it.target || "").toLowerCase()] || it.target || "协作者";
  return `
    <div class="tg-card">
      <div class="card-head">
        <div class="card-title">
          <span>${esc(shortPath(it.workdir) || "纯文字协作")}</span>
          <span class="muted">· ${esc(hostName)} ↔ ${esc(targetName)}</span>
          ${it.mode === "run" ? '<span class="mode-pill">改文件</span>' : ""}
        </div>
        ${it.status === "running" ? '<span class="live-badge">执行中</span>' : ""}
      </div>
      <div class="card-body">
        ${renderTurnPair(it, { key: `tl-${it.id || idx}`, showTargetInSent: false })}
      </div>
    </div>
  `;
}

function render() {
  const feed = document.getElementById("feed");
  const syncPill = document.getElementById("sync-pill");
  if (!lastState) return;

  if (lastState.runningCount > 0) {
    syncPill.className = "sync-pill live";
    syncPill.innerHTML = `<span class="dot pulse"></span><span>${lastState.runningCount} 个任务进行中</span>`;
  } else {
    syncPill.className = "sync-pill";
    syncPill.innerHTML = `<span class="dot"></span><span>三端实时同步 · 共 ${lastState.totalCount} 轮</span>`;
  }

  let html = "";
  if (viewMode === "threads") {
    html = lastState.threads.map(renderThreadCard).filter(Boolean).join("");
  } else {
    const list = lastState.items.filter(matchFilter);
    html = list.map(renderSingleCard).join("");
  }

  const scroll = new Map();
  feed.querySelectorAll("[data-scroll-key]").forEach((el) => {
    scroll.set(el.dataset.scrollKey, {
      top: el.scrollTop,
      atBottom: el.scrollHeight - el.clientHeight - el.scrollTop <= 2,
    });
  });
  feed.innerHTML = html || `<div class="empty">当前筛选条件下还没有协作记录。</div>`;

  feed.querySelectorAll("[data-toggle-sent]").forEach((b) => {
    b.addEventListener("click", () => {
      const k = b.dataset.toggleSent;
      if (expandedSent.has(k)) expandedSent.delete(k); else expandedSent.add(k);
      render();
    });
  });
  feed.querySelectorAll("[data-toggle-trace]").forEach((b) => {
    b.addEventListener("click", () => {
      const k = b.dataset.toggleTrace;
      if (expandedTrace.has(k)) expandedTrace.delete(k); else expandedTrace.add(k);
      render();
    });
  });
  feed.querySelectorAll("[data-toggle-thread]").forEach((b) => {
    b.addEventListener("click", () => {
      const k = b.dataset.toggleThread;
      if (expandedThreads.has(k)) expandedThreads.delete(k); else expandedThreads.add(k);
      render();
    });
  });
  feed.querySelectorAll("[data-scroll-key]").forEach((el) => {
    const old = scroll.get(el.dataset.scrollKey);
    if (el.hasAttribute("data-live-scroll") && (!old || old.atBottom)) {
      el.scrollTop = el.scrollHeight;
    } else if (old) {
      el.scrollTop = old.top;
    }
  });
}

let lastDigest = "";
async function poll() {
  try {
    const res = await fetch("/api/state", { cache: "no-store" });
    if (!res.ok) return;
    const text = await res.text();
    if (text !== lastDigest) {
      lastState = JSON.parse(text);
      render();
      lastDigest = text;
    }
  } catch {
    // Retry transient poll errors on the next tick.
  } finally {
    setTimeout(poll, 1500);
  }
}

document.querySelectorAll("#view-seg .btn").forEach((b) => {
  b.addEventListener("click", () => {
    document.querySelectorAll("#view-seg .btn").forEach((x) => x.classList.remove("active"));
    b.classList.add("active");
    viewMode = b.dataset.view;
    render();
  });
});

document.querySelectorAll("#filter-bar .btn").forEach((b) => {
  b.addEventListener("click", () => {
    document.querySelectorAll("#filter-bar .btn").forEach((x) => x.classList.remove("active"));
    b.classList.add("active");
    filterMode = b.dataset.filter;
    render();
  });
});

poll();
</script>
</body>
</html>
"""


class BoardHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send(self, status: int, content_type: str, body: bytes):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", HTML_PAGE.encode("utf-8"))
        elif parsed.path == "/api/health":
            self._send(200, "application/json; charset=utf-8", b'{"ok":true,"app":"workbench-peers-board"}')
        elif parsed.path == "/api/state":
            qs = urllib.parse.parse_qs(parsed.query)
            limit = int((qs.get("limit") or ["80"])[0])
            payload = json.dumps(build_state(limit), ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", payload)
        else:
            self._send(404, "text/plain; charset=utf-8", b"Not Found")


def main():
    parser = argparse.ArgumentParser(description="本机三方 AI 协作过程可视化看板")
    parser.add_argument("--port", type=int, default=PORT)
    ns = parser.parse_args()
    srv = ThreadingHTTPServer((HOST, ns.port), BoardHandler)
    print(f"workbench-peers board running at http://{HOST}:{ns.port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
