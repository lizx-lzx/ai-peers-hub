"""Local, subscription-only task delegation across Claude, Codex, and Antigravity.

Two tool tiers per peer:
- ask_<peer>(task, workdir="", model="", effort=""): Read-only architecture,
  review, and consultation. If workdir is given, inspects real project files.
- run_<peer>(task, workdir, model="", effort=""): Hands-on execution inside a
  bounded project directory (edit files, refine UI, run sandboxed builds/tests)
  with ancestor/descendant directory locking.

Reliability design:
- No hard total time limit; a non-blocking watchdog terminates only after 30 min
  of zero output and zero workdir file changes (silence timeout).
- Concurrent stdin write + incremental bounded stdout/stderr parsing (constant
  memory even on multi-hour runs) + post-exit drain timeout + full process-group
  SIGTERM -> SIGKILL teardown.
- Explicit optional model & reasoning effort parameters with transparent receipt.
"""
import argparse
import asyncio
import codecs
from collections import deque
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import tempfile
import time
import tomllib
import uuid

from anyio import CancelScope
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import CallToolResult, TextContent

CLI = Path.home() / ".local/bin"
BINARIES = {"claude": "claude", "codex": "codex", "antigravity": "agy"}
ROUTES = {
    "codex": ("claude", "antigravity"),
    "claude": ("codex", "antigravity"),
    "antigravity": ("claude", "codex"),
}

STALL_TIMEOUT = 1800       # 30 minutes of silence -> stalled
WATCHDOG_POLL = 30         # watchdog check tick (seconds)
HEARTBEAT_INTERVAL = 1800  # MCP alive notification interval (30 minutes)
STDIN_WRITE_TIMEOUT = 30.0 # max seconds to push prompt into child stdin
DRAIN_TIMEOUT = 5.0        # max seconds to drain pipes after main process exits
KILL_GRACE = 2.0           # SIGTERM -> SIGKILL grace period (seconds)
NOTIFY_TIMEOUT = 5.0       # max seconds for ctx.info() notification
MAX_LINE_BYTES = 4 * 1024 * 1024  # 4 MiB cap per parsed NDJSON line
MAX_ANSWER_BYTES = 2 * 1024 * 1024  # 2 MiB cap on returned answer
MAX_DIAG_LINES = 40
MAX_SCAN_ENTRIES = 4000
MAX_SCAN_SECONDS = 2.0
MAX_CONCURRENT = 4
LOCK_DIR = Path.home() / ".local/share/rheometer/peers-locks"
HISTORY_DIR = Path.home() / ".local/share/rheometer/peers-logs"
HISTORY_FILE = HISTORY_DIR / "events.jsonl"
LIVE_DIR = HISTORY_DIR / "live"
SESSIONS_FILE = HISTORY_DIR / "sessions.json"
SCRATCH_DIR = Path.home() / ".local/share/rheometer/peers-scratch"
AGY_MODEL_CACHE_FILE = HISTORY_DIR / "agy-model-cache.json"
MAX_HISTORY_ITEMS = 200
MAX_SESSIONS = 400
MAX_HISTORY_FIELD = 100_000
MAX_UI_FIELD = 80_000
MAX_LIVE_CHARS = 12_000
MAX_TRACE_STEPS = 80
LIVE_FLUSH_INTERVAL = 0.8
APP_URI = "ui://workbench-peers/app.html"
APP_HTML_PATH = Path(__file__).with_name("peer_app.html")
INLINE_META = {
    "ui": {"resourceUri": APP_URI},
    "ui/resourceUri": APP_URI,
    "openai/outputTemplate": APP_URI,
}
PANE_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "AI 协作记录"},
            {"type": "global", "title": "AI 协作记录"},
        ]
    },
}
APP_ONLY_META = {"ui": {"visibility": ["app"]}}
UI_EXTENSION = "io.modelcontextprotocol/ui"
UI_MIME = "text/html;profile=mcp-app"
DEPTH_ENV = "WORKBENCH_PEERS_DEPTH"
_IGNORE_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__"}

CODEX_FAMILY_ALIASES = {
    "a": "astra",
    "astra": "astra",
    "s": "sol",
    "sol": "sol",
    "t": "terra",
    "terra": "terra",
    "l": "luna",
    "luna": "luna",
}

AGY_FAMILY_ALIASES = {"flash", "neon", "neon-xhigh", "carbon", "argon", "hydrogen"}

VALID_EFFORTS = {
    "codex": {"low", "medium", "high", "xhigh", "max", "ultra"},
    "claude": {"low", "medium", "high", "xhigh", "max"},
    "antigravity": {"low", "medium", "high", "xhigh", "max"},
}

DEFAULT_EFFORT = {
    "codex": "high",
    "claude": "",
    "antigravity": "",
}

_AGY_MODELS_CACHE: tuple[float, float, list[str]] | None = None
_AGY_ACTIVE_MODEL_CACHE: tuple[float, float, str] | None = None
AGY_MODELS_TTL = 300.0
AGY_ACTIVE_MODEL_TTL = 1800.0

GUIDANCE_ASK_TEXT = (
    "只完成收到的具体任务，直接交回成品或判断。"
    "不要调用任何工具或外部服务，不能访问发起方的文件或对话；材料不足就指出缺什么。"
)
GUIDANCE_ASK_PROJECT = (
    "你是只读参谋与校对角色：可以读取当前工作目录内的相关文件来分析、评审、讨论架构或核对改动，"
    "严禁修改任何文件，不要再派活给其他 AI。直接返回清晰结论和具体依据。"
)
GUIDANCE_RUN = (
    "你是执行工程师：直接在当前工作目录内按要求阅读代码、修改文件并运行必要的构建或测试验证；"
    "不要修改目录外的文件，不要执行 git push、git reset --hard 等破坏性操作，也不要再派活给其他 AI。"
    "完成后返回简洁的执行摘要：修改了哪些文件、跑了哪些验证及结果、是否还有未解决的问题。"
)

_LOOP_SEMAPHORES: dict[int, asyncio.Semaphore] = {}


def _get_semaphore() -> asyncio.Semaphore:
    loop_id = id(asyncio.get_running_loop())
    sem = _LOOP_SEMAPHORES.get(loop_id)
    if sem is None:
        sem = asyncio.Semaphore(MAX_CONCURRENT)
        _LOOP_SEMAPHORES[loop_id] = sem
    return sem


def _read_user_preferred_model(target: str) -> tuple[str, str]:
    """Read the user's own currently selected model & effort from each client's local config."""
    try:
        if target == "codex":
            cfg_path = Path.home() / ".codex/config.toml"
            if cfg_path.exists():
                cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
                return (
                    str(cfg.get("model") or "").strip(),
                    str(cfg.get("model_reasoning_effort") or "").strip().lower(),
                )
        elif target == "claude":
            cfg_path = Path.home() / ".claude/settings.json"
            if cfg_path.exists():
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                return (
                    str(cfg.get("model") or "").strip(),
                    str(cfg.get("effortLevel") or cfg.get("effort") or "").strip().lower(),
                )
        elif target == "antigravity":
            cfg_path = Path.home() / ".gemini/antigravity-cli/settings.json"
            if cfg_path.exists():
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                # Leave model empty if unset so agy natively uses its active default model.
                return (str(cfg.get("model") or "").strip(), "")
    except Exception:
        pass
    return ("", "")


def _resolve_codex_family(family: str) -> str:
    cache_path = Path.home() / ".codex/models_cache.json"
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        for item in data.get("models") or []:
            if not isinstance(item, dict):
                continue
            slug = str(item.get("slug") or "")
            if item.get("visibility") == "list" and slug.endswith(f"-{family}"):
                return slug
    except Exception:
        pass
    raise ValueError(f"在本机 Codex 可用模型缓存里未找到最新 '{family}' 系列模型，请直接传入完整模型名。")


def _agy_settings_mtime() -> float:
    try:
        cfg_path = Path.home() / ".gemini/antigravity-cli/settings.json"
        return cfg_path.stat().st_mtime if cfg_path.exists() else 0.0
    except OSError:
        return 0.0


def _read_agy_cached_model() -> str:
    global _AGY_ACTIVE_MODEL_CACHE
    mtime = _agy_settings_mtime()
    configured, _ = _read_user_preferred_model("antigravity")
    if configured:
        return configured
    now = time.time()
    if _AGY_ACTIVE_MODEL_CACHE:
        expires, saved_mtime, model = _AGY_ACTIVE_MODEL_CACHE
        if 0 < expires - now <= AGY_ACTIVE_MODEL_TTL and saved_mtime == mtime:
            return model
    try:
        data = json.loads(AGY_MODEL_CACHE_FILE.read_text(encoding="utf-8"))
        expires = float(data["ts"]) + AGY_ACTIVE_MODEL_TTL
        model = data["model"]
        if (isinstance(model, str) and model.strip() and data["settingsMtime"] == mtime
                and 0 < expires - now <= AGY_ACTIVE_MODEL_TTL):
            _AGY_ACTIVE_MODEL_CACHE = (expires, mtime, model)
            return model
    except (OSError, KeyError, ValueError, TypeError):
        pass
    return ""


async def _agy_model_slugs(*args: str, timeout: float) -> list[str]:
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        str(CLI / "agy"), *args, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
    ))
    reader = None
    try:
        proc = await asyncio.shield(spawn)
        reader = asyncio.create_task(proc.communicate())
        async with asyncio.timeout(timeout):
            stdout, _ = await asyncio.shield(reader)
    except (asyncio.CancelledError, TimeoutError):
        # Cancellation can arrive before create_subprocess_exec hands us the pgid.
        with CancelScope(shield=True):
            proc = await spawn
            if reader is None:
                reader = asyncio.create_task(proc.communicate())
            await _terminate_process_group(proc.pid, proc)
            await reader
            await proc.wait()
        raise
    if proc.returncode:
        return []
    # Match model identifiers in the CLI's first column, excluding headers and diagnostics.
    return re.findall(r"^[ \t]*((?:gemini|claude|gpt)-[a-z0-9]+[a-z0-9._-]*)\b(?=[ \t\r]|$)",
                      stdout.decode("utf-8", "replace"), re.IGNORECASE | re.MULTILINE)


class _AgyProbe:
    def __init__(self, coroutine):
        self.task = asyncio.create_task(coroutine)
        self.waiters = 0


_AGY_PROBES: dict[tuple, _AgyProbe] = {}


async def _shared_agy_probe(operation, mtime):
    key = (asyncio.get_running_loop(), operation, mtime)
    probe = _AGY_PROBES.get(key)
    if probe is None:
        probe = _AGY_PROBES[key] = _AgyProbe(operation(mtime))
    probe.waiters += 1
    try:
        return await asyncio.shield(probe.task)
    finally:
        probe.waiters -= 1
        if not probe.waiters:
            del _AGY_PROBES[key]
            if not probe.task.done():
                probe.task.cancel()
                with CancelScope(shield=True):
                    await asyncio.gather(probe.task, return_exceptions=True)


async def _probe_agy_active(mtime: float) -> str:
    global _AGY_ACTIVE_MODEL_CACHE
    # Different MCP hosts also share the disk cache. Never block the loop on flock.
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    with (HISTORY_DIR / "agy-model.lock").open("a") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.05)
        cached = _read_agy_cached_model()
        if cached or _agy_settings_mtime() != mtime:
            return cached
        slugs = await _agy_model_slugs("-p", "/model", timeout=30)
        if len(set(slugs)) != 1 or _agy_settings_mtime() != mtime:
            return ""
        model = slugs[0]
        ts = time.time()
        _AGY_ACTIVE_MODEL_CACHE = (ts + AGY_ACTIVE_MODEL_TTL, mtime, model)
        tmp = HISTORY_DIR / f".agy-model-{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp"
        try:
            tmp.write_text(json.dumps({"model": model, "ts": ts, "settingsMtime": mtime}), encoding="utf-8")
            tmp.replace(AGY_MODEL_CACHE_FILE)
        except OSError:
            # The probe succeeded even when the optional disk cache cannot be saved.
            pass
        finally:
            tmp.unlink(missing_ok=True)
        return model


async def _resolve_agy_active_model() -> str:
    cached = _read_agy_cached_model()
    if cached:
        return cached
    try:
        return await _shared_agy_probe(_probe_agy_active, _agy_settings_mtime())
    except (OSError, TimeoutError):
        return ""


async def _probe_agy_families(mtime: float) -> list[str]:
    global _AGY_MODELS_CACHE
    slugs = await _agy_model_slugs("models", timeout=15)
    if _agy_settings_mtime() != mtime:
        return []
    if slugs:
        _AGY_MODELS_CACHE = (time.monotonic() + AGY_MODELS_TTL, mtime, slugs)
    return slugs


async def _resolve_agy_family(alias: str) -> str:
    mtime = _agy_settings_mtime()
    if (_AGY_MODELS_CACHE and time.monotonic() < _AGY_MODELS_CACHE[0]
            and _AGY_MODELS_CACHE[1] == mtime):
        slugs = _AGY_MODELS_CACHE[2]
    else:
        try:
            slugs = await _shared_agy_probe(_probe_agy_families, mtime)
        except (OSError, TimeoutError):
            slugs = []

    if alias == "neon-xhigh":
        patterns = ("-neon-xhigh",)
    elif alias in ("flash", "neon", "carbon", "argon", "hydrogen"):
        patterns = (f"-{alias}-high", f"-{alias}-medium", f"-{alias}")
    else:
        patterns = (alias,)

    for pat in patterns:
        for slug in slugs:
            if slug.endswith(pat) or pat in slug:
                return slug
    raise ValueError(f"在本机 agy 模型列表中未找到 '{alias}' 系列模型，请直接传入完整模型名。")


async def _resolve_model_and_effort(target: str, model: str, effort: str) -> tuple[str, str]:
    pref_model, pref_effort = _read_user_preferred_model(target)
    raw_model = (model or "").strip()
    if raw_model:
        low = raw_model.lower()
        if target == "codex" and low in CODEX_FAMILY_ALIASES:
            resolved_model = _resolve_codex_family(CODEX_FAMILY_ALIASES[low])
        elif target == "antigravity" and low in AGY_FAMILY_ALIASES:
            resolved_model = await _resolve_agy_family(low)
        else:
            resolved_model = raw_model
    else:
        resolved_model = pref_model

    raw_effort = (effort or "").strip().lower()
    if raw_effort:
        if raw_effort not in VALID_EFFORTS[target]:
            allowed = ", ".join(sorted(VALID_EFFORTS[target]))
            raise ValueError(f"{target} 不支持思考力度 '{effort}'（支持：{allowed}）。")
        resolved_effort = raw_effort
    elif pref_effort and pref_effort in VALID_EFFORTS[target]:
        resolved_effort = pref_effort
    else:
        resolved_effort = DEFAULT_EFFORT[target]
    return resolved_model, resolved_effort


def _agy_settings(mode: str, has_workdir: bool) -> str:
    base = {
        "allowNonWorkspaceAccess": False,
        "disableSlashCommands": True,
        "useG1Credits": False,
        "notifications": False,
        "modelProvider": "",
    }
    if mode == "run":
        base.update({
            "agentMode": "auto",
            "enableTerminalSandbox": True,
            "permissions": {"deny": ["mcp(*)"]},
        })
    elif has_workdir:
        base.update({
            "agentMode": "",
            "toolPermission": "request-review",
            "permissions": {"deny": ["mcp(*)", "write_file(*)", "command(*)"]},
        })
    else:
        base.update({
            "agentMode": "",
            "toolPermission": "strict",
            "permissions": {"deny": ["mcp(*)"]},
        })
    return json.dumps(base, separators=(",", ":"))


def _allowed_roots() -> tuple[Path, ...]:
    extra = os.environ.get("WORKBENCH_PEERS_ALLOWED_ROOTS", "").strip()
    roots: list[Path] = []
    if extra:
        for item in extra.split(os.pathsep):
            item = item.strip()
            if item:
                roots.append(Path(item).expanduser().resolve())
    roots.extend([
        (Path.home() / "Documents").resolve(),
        Path(tempfile.gettempdir()).resolve(),
        Path("/tmp").resolve(),
    ])
    seen = []
    for r in roots:
        if r not in seen:
            seen.append(r)
    return tuple(seen)


def _canonical_path(path: Path) -> Path:
    return Path(os.path.normcase(os.path.realpath(str(path))))


def _resolve_workdir(workdir: str, *, required: bool) -> Path | None:
    raw = (workdir or "").strip()
    if not raw:
        if required:
            raise ValueError("执行模式必须提供具体的项目目录 workdir。")
        return None
    target = Path(raw).expanduser().resolve()
    if not target.exists() or not target.is_dir():
        raise ValueError(f"工作目录不存在或不是文件夹：{target}")
    allowed = _allowed_roots()
    if any(target != root and target.is_relative_to(root) for root in allowed):
        return target
    raise ValueError(
        f"目录 {target} 不在允许的工作范围内（仅允许 ~/Documents 下的具体项目子目录或系统临时目录）。"
    )


def _paths_overlap(a: Path, b: Path) -> bool:
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def _group_alive(pgid: int | None) -> bool:
    """Probe existence only. EPERM also indicates the group exists."""
    if type(pgid) is not int or not 1 < pgid <= 2**31 - 1:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_run_lock(fd: int, path: Path) -> tuple[Path | None, int | None]:
    stat = os.fstat(fd)
    raw = os.pread(fd, stat.st_size, 0).decode("utf-8")
    if raw.startswith("/"):  # Older servers store just the canonical path.
        return Path(raw), None
    if not raw:
        return None, None
    header, _, groups = raw.partition("\n")
    record = json.loads(header)
    if stat.st_uid != os.getuid() or record.get("peerRunLock") != path.name:
        raise RuntimeError(f"无法确认目录锁的来源：{path}")
    # Only the launcher appends the PID of a child started in a new session.
    # IDs read from disk are used for signal 0 only, never for termination.
    pgid = int(groups.splitlines()[-1]) if groups else None
    return Path(record["workdir"]), pgid


class _RunLock:
    def __init__(self, fd: int):
        self.fd = fd

    def set_pgid(self, pgid: int) -> None:
        # One append leaves the path header readable during concurrent lock scans.
        os.write(self.fd, f"{pgid}\n".encode("ascii"))


@contextmanager
def _workdir_lock(workdir: Path, *, lock_dir: Path = LOCK_DIR):
    """Serialize overlapping writers, including children orphaned by a server crash."""
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(lock_dir, 0o700)
    canonical = _canonical_path(workdir)
    my_path = lock_dir / f"run-{os.getpid()}-{uuid.uuid4().hex[:10]}.lock"
    my_fd = None
    try:
        registry_fd = os.open(lock_dir / "registry.lock", os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(registry_fd, "r+b") as registry:
            fcntl.flock(registry, fcntl.LOCK_EX)
            for existing in lock_dir.glob("run-*.lock"):
                try:
                    fd = os.open(existing, os.O_RDWR | os.O_NOFOLLOW)
                except FileNotFoundError:
                    continue
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        held = False
                    except BlockingIOError:
                        held = True
                    active_path, pgid = _read_run_lock(fd, existing)
                    if not held and not _group_alive(pgid):
                        existing.unlink(missing_ok=True)
                    elif active_path is None or _paths_overlap(canonical, active_path):
                        raise RuntimeError(
                            f"目录 {workdir} 与正在执行中的 {active_path or existing} 存在路径重叠，"
                            "请等前一个任务完成后再派下一步，避免并行写冲突。"
                        )
                finally:
                    os.close(fd)
            my_fd = os.open(my_path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_APPEND, 0o600)
            fcntl.flock(my_fd, fcntl.LOCK_EX)
            header = {"peerRunLock": my_path.name, "workdir": str(canonical)}
            os.write(my_fd, (json.dumps(header) + "\n").encode())
        yield _RunLock(my_fd)
    finally:
        if my_fd is not None:
            try:
                _, pgid = _read_run_lock(my_fd, my_path)
                if not _group_alive(pgid):
                    my_path.unlink(missing_ok=True)
            finally:
                os.close(my_fd)


def _workdir_fingerprint(workdir: Path | None) -> tuple[int, int, str, bool]:
    """Bounded, symlink-safe structural fingerprint of workdir (runs off event loop)."""
    if workdir is None:
        return (0, 0, "", False)
    deadline = time.monotonic() + MAX_SCAN_SECONDS
    h = hashlib.sha256()
    entries = 0
    total_size = 0
    truncated = False
    stack = [str(workdir)]
    base_len = len(str(workdir))
    while stack:
        if entries >= MAX_SCAN_ENTRIES or time.monotonic() >= deadline:
            truncated = True
            break
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                items = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for entry in items:
            if entries >= MAX_SCAN_ENTRIES or time.monotonic() >= deadline:
                truncated = True
                break
            entries += 1
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            rel = entry.path[base_len:]
            if entry.is_dir(follow_symlinks=False):
                if entry.name in _IGNORE_DIRS:
                    continue
                h.update(f"D|{rel}|{st.st_mtime_ns}\n".encode("utf-8", "replace"))
                stack.append(entry.path)
            else:
                total_size += st.st_size
                h.update(f"F|{rel}|{st.st_mtime_ns}|{st.st_size}\n".encode("utf-8", "replace"))
    return (entries, total_size, h.hexdigest(), truncated)


class _IncrementalSink:
    """Bounded-memory stream parser capturing human-readable work-process steps."""

    def __init__(self, target: str, *, on_live=None, on_session_id=None):
        self.target = target
        self._on_live = on_live
        self._on_session_id = on_session_id
        self._buffers = {True: bytearray(), False: bytearray()}
        self._discard_line = {True: False, False: False}
        self.line_truncated = False
        self.diag_tail: deque[str] = deque(maxlen=MAX_DIAG_LINES)
        self.actual_model = ""
        self.actual_effort = ""
        self.session_id = ""
        self.claude_result: dict | None = None
        self.agy_result: dict | None = None
        self.live_phase = "思考中…"
        self.trace: list[str] = []
        self.trace_total = 0
        self.live_text = ""
        self._last_flush = -float("inf")
        self._flush_timer: asyncio.TimerHandle | None = None
        self._codex_sep_count = 0
        self._codex_section = ""
        self._seen_agy_tools: set[int] = set()

    def _capture_session_id(self, raw: object):
        sid = str(raw or "").strip()
        if not sid or self.session_id:
            return
        self.session_id = sid
        if self._on_session_id is not None:
            try:
                self._on_session_id(sid)
            except Exception:
                pass

    @staticmethod
    def _short_hint(val: object, limit: int = 72) -> str:
        s = re.sub(r"\s+", " ", str(val or "")).strip()
        if len(s) > limit:
            return s[: limit - 1] + "…"
        return s

    def _emit_live(self, *, force: bool = False):
        if self._on_live is None:
            return
        now = time.monotonic()
        delay = self._last_flush + LIVE_FLUSH_INTERVAL - now
        if delay > 0 and not force:
            if self._flush_timer is None:
                self._flush_timer = asyncio.get_running_loop().call_later(delay, self.flush_live)
            return
        self.cancel_live_timer()
        self._last_flush = now
        self._on_live(list(self.trace), self.live_phase, self.actual_model, self.actual_effort, self.live_text)

    def cancel_live_timer(self):
        if self._flush_timer is not None:
            self._flush_timer.cancel()
            self._flush_timer = None

    def _push_step(self, step: str, *, phase: str = "", force_flush: bool = False):
        if phase:
            self.live_phase = phase
        clean = step.strip()
        if clean:
            if not self.trace or self.trace[-1] != clean:
                self.trace.append(clean)
                self.trace_total += 1
                if len(self.trace) > MAX_TRACE_STEPS:
                    del self.trace[0]
        self._emit_live(force=force_flush)

    def _append_live_text(self, text: str, *, newline: bool = False):
        if not text:
            return
        self.live_phase = "正在回复…"
        if newline and self.live_text and not self.live_text.endswith("\n"):
            self.live_text += "\n"
        self.live_text += text
        if len(self.live_text) > 4000:
            self.live_text = self.live_text[-4000:]
        self._emit_live(force=False)

    def flush_live(self):
        self._emit_live(force=True)

    def feed_stdout(self, chunk: bytes):
        self._consume_lines(chunk, is_stdout=True)

    def feed_stderr(self, chunk: bytes):
        self._consume_lines(chunk, is_stdout=False)

    def finish(self):
        self._consume_lines(b"\n", is_stdout=True)
        self._consume_lines(b"\n", is_stdout=False)
        self.flush_live()

    def _consume_lines(self, chunk: bytes, *, is_stdout: bool):
        buf = self._buffers[is_stdout]
        start = 0
        while start < len(chunk):
            newline = chunk.find(b"\n", start)
            end = len(chunk) if newline < 0 else newline
            if not self._discard_line[is_stdout]:
                if len(buf) + end - start > MAX_LINE_BYTES:
                    self.line_truncated = True
                    self._discard_line[is_stdout] = True
                    buf.clear()
                else:
                    buf.extend(memoryview(chunk)[start:end])
            if newline < 0:
                break
            if buf:
                self._handle_line(buf.decode("utf-8", "replace"), is_stdout=is_stdout)
                buf.clear()
            self._discard_line[is_stdout] = False
            start = newline + 1

    def _handle_line(self, raw_line: str, *, is_stdout: bool):
        line = raw_line.strip()
        if not line:
            return
        if not is_stdout:
            self.diag_tail.append(line[:400])
            if self.target == "codex":
                if line == "--------":
                    self._codex_sep_count += 1
                    return
                if self._codex_sep_count == 1:
                    m = re.match(r"^model:\s*(.+)$", line, re.IGNORECASE)
                    if m and not self.actual_model:
                        self.actual_model = m.group(1).strip()
                        self.live_phase = "深度思考中…"
                        self._emit_live(force=True)
                        return
                    e = re.match(r"^reasoning effort:\s*(.+)$", line, re.IGNORECASE)
                    if e and not self.actual_effort:
                        self.actual_effort = e.group(1).strip()
                        return
                    sm = re.match(r"^session id:\s*(\S+)$", line, re.IGNORECASE)
                    if sm:
                        self._capture_session_id(sm.group(1))
                        return
                    return
                if self._codex_sep_count < 2:
                    return
                low = line.lower()
                if low.rstrip(":") in ("user", "thinking", "exec", "codex", "file update"):
                    self._codex_section = low.rstrip(":")
                    if self._codex_section == "thinking":
                        self.live_phase = "深度思考中…"
                        self._emit_live(force=False)
                    elif self._codex_section == "codex":
                        self.live_phase = "正在回复…"
                        self._emit_live(force=False)
                    return
                if low.startswith(("tokens used", "session id:", "workdir:", "provider:", "approval:", "sandbox:", "reasoning summaries:")):
                    return
                if self._codex_section in ("user", ""):
                    return
                if self._codex_section == "codex":
                    self._append_live_text(line, newline=True)
                    return
                if self._codex_section == "exec":
                    cmd = re.match(r"^/bin/\w+\s+-lc\s+(.+)$", line)
                    if cmd:
                        command = cmd[1].rsplit(" in /", 1)[0]
                        try:
                            words = shlex.split(cmd[1])
                        except ValueError:
                            words = []
                        if len(words) == 1 or words[1:2] == ["in"]:
                            command = words[0]
                        self._push_step(f"⚡ 运行：{self._short_hint(command, 68)}", phase="执行命令中…", force_flush=True)
                    outcome = re.search(r"(?:^|\s)(succeeded|exited (?:with code )?(-?\d+)) in ([\d.]+m?s):?$", low)
                    if outcome:
                        if outcome[2] in (None, "0"):
                            self._push_step(f"✓ 命令通过（{outcome[3]}）", phase="检查结果中…")
                        else:
                            self._push_step(f"✗ 命令失败（退出码 {outcome[2]}）", phase="排查报错中…", force_flush=True)
                        return
                changed = re.match(r"^(?:\*\*\* (?:Update|Add|Delete) File:\s*|[MAD]\s+)(.+)$", line)
                if changed:
                    fname = re.sub(r"^(?:[MAD]\s+)+", "", changed[1]).strip()
                    self._push_step(f"✏️ 修改：{self._short_hint(fname, 68)}", phase="修改代码中…", force_flush=True)
                    return
            return

        if self.target == "claude":
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                return
            if not isinstance(event, dict):
                return
            etype = event.get("type")
            if etype == "system" and event.get("subtype") == "init":
                self._capture_session_id(event.get("session_id"))
                if event.get("model"):
                    self.actual_model = str(event["model"])
                    self.live_phase = "思考中…"
                    self._emit_live(force=True)
            elif etype == "user":
                for blk in (event.get("message") or {}).get("content") or []:
                    if isinstance(blk, dict) and blk.get("type") == "tool_result" and blk.get("is_error"):
                        self._push_step("✗ 工具调用失败", phase="处理异常中…", force_flush=True)
            elif etype == "assistant":
                msg = event.get("message") or {}
                for blk in msg.get("content") or []:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "tool_use":
                        tname = str(blk.get("name") or "tool")
                        inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                        if tname in ("Read", "Glob", "Grep"):
                            target_s = inp.get("file_path") or inp.get("path") or inp.get("pattern") or ""
                            self._push_step(f"📖 查看：{self._short_hint(target_s, 68)}", phase="阅读项目中…", force_flush=True)
                        elif tname in ("Edit", "Write", "NotebookEdit"):
                            target_s = inp.get("file_path") or inp.get("path") or ""
                            self._push_step(f"✏️ 修改：{self._short_hint(target_s, 68)}", phase="修改代码中…", force_flush=True)
                        elif tname == "Bash":
                            cmd_s = inp.get("command") or ""
                            self._push_step(f"⚡ 运行：{self._short_hint(cmd_s, 68)}", phase="执行命令中…", force_flush=True)
                        else:
                            self._push_step(f"🔧 {tname}", phase=f"执行 {tname}…", force_flush=True)
                    elif btype == "text" and blk.get("text"):
                        self._append_live_text(str(blk["text"]), newline=True)
            elif etype == "result":
                self._capture_session_id(event.get("session_id"))
                self.claude_result = {
                    "is_error": bool(event.get("is_error")),
                    "subtype": str(event.get("subtype") or ""),
                    "result": str(event.get("result") or "")[:MAX_ANSWER_BYTES],
                }
        elif self.target == "antigravity":
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                return
            if not isinstance(event, dict):
                return
            ev = event.get("event")
            if ev == "init" and isinstance(event.get("init"), dict):
                self._capture_session_id(
                    event.get("conversation_id") or event["init"].get("conversation_id") or event.get("session_id")
                )
                if event["init"].get("model"):
                    self.actual_model = str(event["init"]["model"])
                self.live_phase = "思考中…"
                self._emit_live(force=True)
            elif ev == "step_update" and isinstance(event.get("step_update"), dict):
                su = event["step_update"]
                stype = su.get("step_type")
                sidx = int(su.get("step_index") or 0)
                if stype == "tool":
                    tname = str(su.get("tool_name") or "tool")
                    tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                    params = tinfo.get("parameters") if isinstance(tinfo.get("parameters"), dict) else {}
                    state = su.get("state")
                    if state == "ACTIVE" or sidx not in self._seen_agy_tools:
                        self._seen_agy_tools.add(sidx)
                        if tname in ("read_file", "view_file", "grep_search", "find_by_name", "list_dir"):
                            hint = params.get("Path") or params.get("AbsolutePath") or params.get("Query") or params.get("DirectoryPath") or ""
                            self._push_step(f"📖 查看：{self._short_hint(hint, 68)}", phase="阅读项目中…", force_flush=True)
                        elif tname in ("edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"):
                            hint = params.get("Path") or params.get("TargetFile") or ""
                            self._push_step(f"✏️ 修改：{self._short_hint(hint, 68)}", phase="修改代码中…", force_flush=True)
                        elif tname == "run_command":
                            hint = params.get("CommandLine") or ""
                            self._push_step(f"⚡ 运行：{self._short_hint(hint, 68)}", phase="执行命令中…", force_flush=True)
                        else:
                            self._push_step(f"🔧 {tname}", phase=f"执行 {tname}…", force_flush=True)
                    if state == "ERROR":
                        self._push_step(f"✗ {tname} 失败", phase="处理异常中…", force_flush=True)
                elif stype == "agent_response" and su.get("text_delta"):
                    self._append_live_text(str(su["text_delta"]), newline=False)
            elif ev == "result" and isinstance(event.get("result"), dict):
                r = event["result"]
                self.agy_result = {
                    "status": str(r.get("status") or ""),
                    "response": str(r.get("response") or "")[:MAX_ANSWER_BYTES],
                    "error": str(r.get("error") or "")[:400],
                }


def _classify_failure(target: str, returncode: int, diag_tail: deque[str], requested_model: str) -> str:
    joined = "\n".join(diag_tail)
    low = joined.lower()
    if "model_not_in_accessible_catalog" in low or "is not supported when using codex" in low or "invalid model selection" in low or "model_not_found" in low:
        hint = "（可先在终端执行 `codex update` 升级本机 Codex CLI 后再试）" if target == "codex" else ""
        model_label = requested_model or "默认模型"
        return f"{target} 拒绝了模型 {model_label}：当前本机 CLI/账号目录不支持该模型{hint}。"
    if "authentication required" in low or "not logged in" in low or "unauthorized" in low or "invalid api key" in low:
        return f"{target} 认证失败（退出码 {returncode}）。请先在终端核对本机 {BINARIES[target]} 的个人订阅登录状态。"
    if "rate_limit" in low or "quota" in low or "429" in low or "insufficient" in low:
        return f"{target} 触发限流或额度不足（退出码 {returncode}）。请稍后重试或切换模型/档位。"
    return f"{target} 未完成（退出码 {returncode}）。请核对该客户端的订阅、登录、额度和服务状态。"


async def _terminate_process_group(pgid: int, proc: asyncio.subprocess.Process):
    """Terminate the entire process group (main + any descendants), SIGTERM then SIGKILL."""
    if proc.returncode is None or _group_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        deadline = time.monotonic() + KILL_GRACE
        while time.monotonic() < deadline:
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=0.1)
                except asyncio.TimeoutError:
                    pass
            if proc.returncode is not None and not _group_alive(pgid):
                return
            await asyncio.sleep(0.1)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    if proc.returncode is None:
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass


async def _run_process_with_watchdog(
    proc: asyncio.subprocess.Process,
    stdin_bytes: bytes,
    *,
    target: str,
    workdir: Path | None,
    sink: _IncrementalSink,
    stall_timeout: float = STALL_TIMEOUT,
    poll_interval: float = WATCHDOG_POLL,
    heartbeat_interval: float = HEARTBEAT_INTERVAL,
    stdin_timeout: float = STDIN_WRITE_TIMEOUT,
    drain_timeout: float = DRAIN_TIMEOUT,
    on_started=None,
    ctx: Context | None = None,
) -> None:
    pgid = proc.pid
    start = time.monotonic()
    last_activity = start
    next_heartbeat = start + heartbeat_interval

    async def write_stdin():
        if proc.stdin is None:
            return
        try:
            view = memoryview(stdin_bytes)
            offset = 0
            chunk_size = 16384
            while offset < len(view):
                proc.stdin.write(view[offset:offset + chunk_size])
                await proc.stdin.drain()
                offset += chunk_size
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    async def pump(stream: asyncio.StreamReader | None, is_stdout: bool):
        nonlocal last_activity
        if stream is None:
            return
        while True:
            chunk = await stream.read(8192)
            if not chunk:
                break
            if is_stdout:
                sink.feed_stdout(chunk)
            else:
                sink.feed_stderr(chunk)
            last_activity = time.monotonic()

    async def watch_activity():
        nonlocal last_activity, next_heartbeat
        last_fp = await asyncio.to_thread(_workdir_fingerprint, workdir)
        while proc.returncode is None:
            if stdin_task.done() and not stdin_task.cancelled():
                exc = stdin_task.exception()
                if exc is not None:
                    if isinstance(exc, asyncio.TimeoutError):
                        raise RuntimeError(f"{target} 长时间未读取输入提示词，已中止以防死锁。") from None
                    raise RuntimeError(f"{target} 写入输入流失败：{type(exc).__name__}") from None
            for reader_name, rtask in (("stdout", out_task), ("stderr", err_task)):
                if rtask.done() and not rtask.cancelled():
                    exc = rtask.exception()
                    if exc is not None:
                        raise RuntimeError(f"{target} 读取 {reader_name} 失败：{type(exc).__name__}") from None

            await asyncio.sleep(poll_interval)
            if proc.returncode is not None:
                break

            now = time.monotonic()
            if workdir is not None:
                current_fp = await asyncio.to_thread(_workdir_fingerprint, workdir)
                if current_fp[:3] != last_fp[:3]:
                    last_fp = current_fp
                    last_activity = now

            idle = now - last_activity
            if idle >= stall_timeout:
                mins = max(1, round(stall_timeout / 60))
                raise RuntimeError(
                    f"{target} 已连续 {mins} 分钟无任何输出或文件变化（静默超时），已自动终止。"
                )

            if now >= next_heartbeat:
                next_heartbeat = now + heartbeat_interval
                elapsed_mins = round((now - start) / 60)
                idle_mins = round(idle / 60)
                if ctx is not None:
                    try:
                        await asyncio.wait_for(
                            ctx.info(
                                f"{target} 仍在运行中（已运行 {elapsed_mins} 分钟，最近进展在 {idle_mins} 分钟前）。"
                            ),
                            timeout=NOTIFY_TIMEOUT,
                        )
                    except Exception:
                        pass

    async def push_progress():
        if ctx is None:
            return
        sent_total = 0
        last_sent_text = ""
        has_progress_token = bool(
            getattr(getattr(ctx, "request_context", None), "meta", None)
            and getattr(ctx.request_context.meta, "progressToken", None) is not None
        )
        while proc.returncode is None:
            await asyncio.sleep(1.5)
            if proc.returncode is not None:
                break
            cur_total = sink.trace_total
            if cur_total > sent_total and sink.trace:
                latest = sink.trace[-1]
                sent_total = cur_total
                if latest and latest != last_sent_text:
                    last_sent_text = latest
                    msg = f"[{target}] {latest}"
                    try:
                        if has_progress_token:
                            await asyncio.wait_for(
                                ctx.report_progress(progress=float(cur_total), message=msg),
                                timeout=2.0,
                            )
                        else:
                            await asyncio.wait_for(ctx.info(msg), timeout=2.0)
                    except Exception:
                        pass

    tasks = []
    try:
        if on_started is not None:
            on_started()
        stdin_task = asyncio.create_task(asyncio.wait_for(write_stdin(), timeout=stdin_timeout))
        out_task = asyncio.create_task(pump(proc.stdout, True))
        err_task = asyncio.create_task(pump(proc.stderr, False))
        monitor = asyncio.create_task(watch_activity())
        tasks.extend((stdin_task, out_task, err_task, monitor))
        if ctx is not None:
            tasks.append(asyncio.create_task(push_progress()))
        # asyncio Process.wait() can wait for pipe EOF even after the child exits.
        # Inherited pipes must not delay the start of the drain deadline.
        while proc.returncode is None:
            await asyncio.wait((monitor,), timeout=0.1)
            if monitor.done():
                monitor.result()
                break
        # Main process exited: give pipes a bounded grace window so stray descendants cannot hang EOF.
        try:
            await asyncio.wait_for(asyncio.gather(out_task, err_task), timeout=drain_timeout)
        except asyncio.TimeoutError:
            pass
        sink.finish()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        sink.cancel_live_timer()
        # MCP uses cancel scopes, which can cancel every subsequent await.
        with CancelScope(shield=True):
            cleanup = asyncio.create_task(_terminate_process_group(pgid, proc))
            try:
                await asyncio.shield(cleanup)
            finally:
                await cleanup
                await asyncio.gather(*tasks, return_exceptions=True)


def _format_duration(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}s"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m{rem:02d}s"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h{mins:02d}m"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_TRUNCATED = "\n…（已截断）"


def _bounded_field(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[:limit - len(_TRUNCATED)] + _TRUNCATED


def _read_codex_answer(path: Path) -> str:
    with path.open("rb") as f:
        data = f.read(MAX_ANSWER_BYTES + 1)
    if len(data) <= MAX_ANSWER_BYTES:
        return data.decode("utf-8", "replace").strip()
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    return decoder.decode(data[:MAX_ANSWER_BYTES], final=False).strip() + _TRUNCATED


def _read_history_records() -> list[dict]:
    try:
        lines = HISTORY_FILE.read_text(encoding="utf-8", errors="replace").split("\n")
    except FileNotFoundError:
        return []
    items = []
    for raw in lines:
        if raw:
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                items.append(obj)
    return items


def _upsert_history(entry: dict) -> bool:
    """Thread/process-safe rolling JSONL history store (private, outside Git)."""
    try:
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(HISTORY_DIR, 0o700)
        except OSError:
            pass
        sanitized = dict(entry)
        for field in ("task", "answer", "error"):
            if field in sanitized and isinstance(sanitized[field], str):
                sanitized[field] = _bounded_field(sanitized[field], MAX_HISTORY_FIELD)
        lock_fd = os.open(str(HISTORY_DIR / "history.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            items = _read_history_records()
            replaced = False
            eid = sanitized.get("id")
            if eid:
                for i, existing in enumerate(items):
                    if existing.get("id") == eid:
                        items[i] = {**existing, **sanitized}
                        replaced = True
                        break
            if not replaced:
                items.append(sanitized)
            if len(items) > MAX_HISTORY_ITEMS:
                items = items[-MAX_HISTORY_ITEMS:]
            tmp_path = HISTORY_DIR / f".events-{os.getpid()}-{uuid.uuid4().hex[:6]}.tmp"
            tmp_path.write_text(
                "\n".join(json.dumps(x, ensure_ascii=False) for x in items) + ("\n" if items else ""),
                encoding="utf-8",
            )
            os.replace(tmp_path, HISTORY_FILE)
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
    except Exception:
        # A failed terminal write leaves the last snapshot available for recovery.
        return False
    return True


def _write_live_snapshot(event_id: str, payload: dict) -> None:
    try:
        LIVE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(LIVE_DIR, 0o700)
        except OSError:
            pass
        tmp = LIVE_DIR / f".{event_id}-{os.getpid()}.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, LIVE_DIR / f"{event_id}.json")
    except Exception:
        pass


def _remove_live_snapshot(event_id: str) -> None:
    try:
        (LIVE_DIR / f"{event_id}.json").unlink(missing_ok=True)
    except OSError:
        pass


def _load_live_snapshots(*, include_interrupted: bool = False, require_pgid: bool = False) -> list[dict]:
    out: list[dict] = []
    try:
        if not LIVE_DIR.exists():
            return []
        now = time.time()
        for p in LIVE_DIR.glob("*.json"):
            try:
                obj = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                if not isinstance(obj, dict):
                    continue
                if require_pgid and ("pgid" not in obj or obj.get("status") != "running"):
                    continue
                if "pgid" in obj:
                    alive = _group_alive(obj["pgid"])
                else:
                    alive = now - p.stat().st_mtime <= 86400  # Legacy snapshot.
                if not alive:
                    if now - p.stat().st_mtime > 86400:
                        p.unlink(missing_ok=True)
                        continue
                    if not include_interrupted:
                        continue
                    obj["status"] = "interrupted"
                out.append(obj)
            except Exception:
                continue
    except Exception:
        return []
    out.sort(key=lambda x: str(x.get("startedAt") or ""), reverse=True)
    return out


def _load_history(limit: int = 60, *, include_live_only: bool = False) -> list[dict]:
    try:
        items = _read_history_records()
    except OSError:
        items = []
    live_by_id = {x["id"]: x for x in _load_live_snapshots(include_interrupted=True) if x.get("id")}
    terminal_by_id = None
    out = []
    for it in reversed(items[-max(1, min(limit, MAX_HISTORY_ITEMS)):]):
        live = live_by_id.pop(it.get("id"), None)
        interrupted = False
        if it.get("status") == "running":
            if (live and live.get("status") != "interrupted"
                    and ("pgid" in live or "pgid" not in it or _group_alive(it["pgid"]))):
                it = {**it, **live}
            else:
                # The terminal upsert precedes unlink. Re-read once for this entire batch.
                if terminal_by_id is None:
                    try:
                        terminal_by_id = {x["id"]: x for x in _read_history_records()
                                          if x.get("status") in ("done", "error", "canceled") and x.get("id")}
                    except OSError:
                        terminal_by_id = {}
                terminal = terminal_by_id.get(it.get("id"))
                interrupted = terminal is None
                it = terminal or {**it, **(live or {})}
        fields = ("id", "status", "host", "target", "mode", "workdir", "task", "trace", "answer", "error",
                  "model", "effort", "elapsed", "startedAt", "finishedAt", "livePhase", "liveText",
                  "sessionId", "sessionTurn")
        copy = {key: it[key] for key in fields if key in it}
        if interrupted:
            copy["status"] = "interrupted"
            copy.pop("livePhase", None)
        for field in ("task", "error"):
            if isinstance(copy.get(field), str) and len(copy[field]) > 20_000:
                copy[field] = copy[field][:20_000] + "\n…（已截断，完整记录见本机日志）"
        if isinstance(copy.get("answer"), str) and len(copy["answer"]) > 8_000:
            copy["answer"] = copy["answer"][:8_000] + "\n…（已截断）"
        out.append(copy)
    if include_live_only:
        finished = {x.get("id") for x in items if x.get("status") in ("done", "error", "canceled")}
        extras = [x for eid, x in live_by_id.items() if x.get("status") == "running" and eid not in finished]
        return extras + out
    return out


def _task_hash(task: str) -> str:
    return hashlib.sha256(task.strip().encode("utf-8")).hexdigest()


def _match_live(live: list[dict], *, task: str, workdir: str, task_prefix: str,
                target: str, mode: str, host: str, task_hash: str) -> dict | None:
    directory = str(_canonical_path(Path(workdir.strip()).expanduser())) if workdir.strip() else ""
    digest = _task_hash(task) if task.strip() else task_hash
    prefix = task_prefix.lstrip()
    # A second route may still be starting (or already finished) even with one live file.
    if not target or (not digest and not prefix) or (task_hash and digest != task_hash):
        return None
    matches = []
    for item in live:
        if item.get("workdir") != directory or item.get("host") != host:
            continue
        if item.get("target") != target or (mode and item.get("mode") != mode):
            continue
        text = item.get("task") or ""
        if digest and (item.get("taskHash") or _task_hash(text)) != digest:
            continue
        if prefix and not text.lstrip().startswith(prefix):
            continue
        matches.append(item)
    return matches[0] if len(matches) == 1 else None


def _read_sessions_raw() -> tuple[dict[str, dict], int]:
    """Read session ledger, distinguishing missing file from corrupted JSON/IO error."""
    try:
        raw = SESSIONS_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, 0
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("sessions.json 顶层格式损坏")
    if isinstance(data.get("sessions"), dict):
        seq = int(data.get("_seq") or 0)
        sessions = {k: v for k, v in data["sessions"].items() if isinstance(v, dict)}
        return sessions, seq
    # Backward-compatible flat format from earlier runs.
    sessions = {k: v for k, v in data.items() if isinstance(v, dict)}
    max_seq = max((int(v.get("seq") or 0) for v in sessions.values()), default=0)
    return sessions, max_seq


def _read_sessions() -> dict[str, dict]:
    sessions, _ = _read_sessions_raw()
    return sessions


def _record_session(
    session_id: str,
    *,
    target: str,
    workdir: str,
    turns: int | None = None,
    last_status: str = "done",
    scratch_dir: str = "",
) -> bool:
    if not session_id:
        return False
    try:
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(HISTORY_DIR, 0o700)
        except OSError:
            pass
        lock_fd = os.open(str(HISTORY_DIR / "history.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            # Refuse to clobber a corrupted ledger file.
            sessions, seq = _read_sessions_raw()
            prev = sessions.get(session_id) if isinstance(sessions.get(session_id), dict) else {}
            if prev and (prev.get("target") != target or str(prev.get("workdir") or "") != workdir):
                return False
            seq += 1
            prev_turns = int(prev.get("turns") or 0)
            saved_turns = prev_turns if turns is None else max(prev_turns, int(turns))
            sessions[session_id] = {
                "target": target,
                "workdir": workdir,
                "turns": saved_turns,
                "lastStatus": last_status,
                "scratchDir": scratch_dir or str(prev.get("scratchDir") or ""),
                "seq": seq,
                "updatedAt": _utc_now_iso(),
            }
            if len(sessions) > MAX_SESSIONS:
                ordered = sorted(
                    sessions.items(),
                    key=lambda kv: (int((kv[1] or {}).get("seq") or 0), str((kv[1] or {}).get("updatedAt") or "")),
                    reverse=True,
                )
                sessions = dict(ordered[:MAX_SESSIONS])
            tmp = HISTORY_DIR / f".sessions-{os.getpid()}-{uuid.uuid4().hex[:6]}.tmp"
            tmp.write_text(
                json.dumps({"_seq": seq, "sessions": sessions}, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, SESSIONS_FILE)
            return True
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
    except Exception:
        return False


@contextmanager
def _session_lock(session_id: str):
    """Cross-process exclusive lock preventing two calls from resuming the same session simultaneously."""
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(LOCK_DIR, 0o700)
    except OSError:
        pass
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
    lock_path = LOCK_DIR / f"session-{digest}.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"会话 {session_id[:8]} 正在运行中，请等待本轮完成后再续聊。") from None
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _resolve_resume_session(target: str, workdir: Path | None, requested: str) -> tuple[str, int, str]:
    req = (requested or "").strip()
    if not req:
        return ("", 1, "")
    canon_dir = str(_canonical_path(workdir)) if workdir is not None else ""
    try:
        sessions = _read_sessions()
    except Exception as exc:
        raise RuntimeError(f"会话台账读取失败（{type(exc).__name__}），无法安全续聊，请留空 session_id 开启新会话。") from None
    if req.lower() == "last":
        candidates = [
            (sid, info)
            for sid, info in sessions.items()
            if isinstance(info, dict)
            and info.get("target") == target
            and str(info.get("workdir") or "") == canon_dir
            and int(info.get("turns") or 0) >= 1
        ]
        if not candidates:
            raise ValueError(f"当前目录还没有可续聊的 {target} 会话，请留空 session_id 开启新会话。")
        sid, info = max(
            candidates,
            key=lambda kv: (int(kv[1].get("seq") or 0), str(kv[1].get("updatedAt") or "")),
        )
    else:
        if req in sessions and isinstance(sessions[req], dict):
            sid, info = req, sessions[req]
        else:
            matches = [
                (k, v) for k, v in sessions.items()
                if len(req) >= 8 and k.startswith(req) and isinstance(v, dict)
            ]
            if len(matches) == 1:
                sid, info = matches[0]
            elif len(matches) > 1:
                raise ValueError(f"会话前缀 '{req}' 匹配到多个会话，请传入完整 session_id。")
            else:
                raise ValueError(f"未找到由三端协作创建的会话 '{req}'（可能已过期或非本工具创建），请留空 session_id 开启新会话。")
        if info.get("target") != target:
            raise ValueError(f"会话 '{sid}' 属于 {info.get('target')}，不能跨客户端用于 {target}。")
        if str(info.get("workdir") or "") != canon_dir:
            raise ValueError("会话绑定目录与当前 workdir 不一致；换项目或换纯文字模式请留空 session_id 开启新会话。")

    next_turn = max(1, int(info.get("turns") or 0)) + 1
    scratch_dir = str(info.get("scratchDir") or "")
    return (sid, next_turn, scratch_dir)


async def _exec_peer(
    target: str,
    task: str,
    mode: str,
    workdir: Path | None,
    *,
    host: str = "",
    model: str = "",
    effort: str = "",
    session_id: str = "",
    run_lock: _RunLock | None = None,
    ctx: Context | None = None,
) -> dict:
    depth = int(os.environ.get(DEPTH_ENV, "0") or "0")
    if depth >= 1:
        raise RuntimeError("检测到嵌套委派，已阻止循环调用其他 AI。")

    resume_id, session_turn, saved_scratch = _resolve_resume_session(target, workdir, session_id)
    with ExitStack() as stack:
        if resume_id:
            stack.enter_context(_session_lock(resume_id))
            # Re-read turn and scratchDir inside the exclusive session lock.
            resume_id, session_turn, saved_scratch = _resolve_resume_session(target, workdir, resume_id)

        start_ts = time.monotonic()
        event_id = uuid.uuid4().hex[:12]
        started_at = _utc_now_iso()
        canon_workdir = str(_canonical_path(workdir)) if workdir is not None else ""
        if workdir is not None:
            scratch_dir_str = ""
            effective_cwd = str(workdir)
        else:
            if saved_scratch and Path(saved_scratch).is_dir():
                scratch_path = Path(saved_scratch)
            else:
                scratch_path = SCRATCH_DIR / f"s-{event_id}"
                scratch_path.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(SCRATCH_DIR, 0o700)
                    os.chmod(scratch_path, 0o700)
                except OSError:
                    pass
            scratch_dir_str = str(scratch_path)
            effective_cwd = scratch_dir_str

        base_record = {
            "id": event_id,
            "view": "card",
            "status": "running",
            "host": host or "cli",
            "target": target,
            "mode": mode,
            "workdir": canon_workdir,
            "task": task,
            "taskHash": _task_hash(task),
            "sessionId": resume_id,
            "sessionTurn": session_turn,
            "model": model or "本机常用默认",
            "effort": effort or "CLI默认",
            "startedAt": started_at,
        }

        # Only the vendor's own saved login, never inherited provider keys or proxy overrides.
        env = {
            k: os.environ[k]
            for k in ("HOME", "PATH", "LANG", "LC_ALL", "TMPDIR", "USER", "LOGNAME")
            if k in os.environ
        }
        env[DEPTH_ENV] = str(depth + 1)

        guidance = (
            GUIDANCE_RUN
            if mode == "run"
            else (GUIDANCE_ASK_PROJECT if workdir is not None else GUIDANCE_ASK_TEXT)
        )

        def _push_live(trace_steps: list[str], phase: str, actual_m: str, actual_e: str, live_text: str = ""):
            _write_live_snapshot(
                event_id,
                {
                    **base_record,
                    "model": actual_m or base_record["model"],
                    "effort": actual_e or base_record["effort"],
                    "livePhase": phase,
                    "liveText": live_text,
                    "trace": trace_steps,
                    "elapsed": _format_duration(time.monotonic() - start_ts),
                },
            )

        def _on_session_id(sid: str):
            if resume_id:
                # Never rebind an existing resumed session to an unexpected foreign ID.
                return
            if not base_record.get("sessionId"):
                base_record["sessionId"] = sid
                _record_session(
                    sid, target=target, workdir=canon_workdir,
                    turns=0, last_status="running", scratch_dir=scratch_dir_str,
                )
                sink.flush_live()

        sink = _IncrementalSink(target, on_live=_push_live, on_session_id=_on_session_id)
        terminal_saved = False
        model_probe_task: asyncio.Task[None] | None = None
        try:
            resolved_model, resolved_effort = await _resolve_model_and_effort(target, model, effort)
            effective_initial_model = resolved_model or (_read_agy_cached_model() if target == "antigravity" else "")
            base_record.update(model=effective_initial_model or target, effort=resolved_effort or "CLI默认")
            with tempfile.TemporaryDirectory(prefix="workbench-peer-") as tmp:
                cwd = effective_cwd
                last = Path(tmp) / "answer.txt"
                resume_prompt = f"【同会话续聊 · 请严格遵守本轮权限与边界】\n{guidance}\n\n{task}"
                if target == "claude":
                    if mode == "run":
                        args = [
                            "-p", "--safe-mode", "--permission-mode", "auto",
                            "--permission-prompts", "none", "--strict-mcp-config",
                            "--system-prompt-snapshot", "off",
                            "--verbose", "--output-format", "stream-json",
                            "--append-system-prompt", guidance,
                        ]
                    elif workdir is not None:
                        args = [
                            "-p", "--safe-mode", "--restricted", "--tools", "Read,Glob,Grep",
                            "--permission-prompts", "none", "--strict-mcp-config",
                            "--system-prompt-snapshot", "off",
                            "--verbose", "--output-format", "stream-json",
                            "--append-system-prompt", guidance,
                        ]
                    else:
                        args = [
                            "-p", "--safe-mode", "--restricted", "--tools", "",
                            "--strict-mcp-config",
                            "--system-prompt-snapshot", "off",
                            "--verbose", "--output-format", "stream-json",
                            "--append-system-prompt", guidance,
                        ]
                    if resume_id:
                        args[1:1] = ["--resume", resume_id]
                    if resolved_model:
                        args.extend(["--model", resolved_model])
                    if resolved_effort:
                        args.extend(["--effort", resolved_effort])
                    prompt = task
                elif target == "codex":
                    if resume_id:
                        if mode == "run":
                            args = [
                                "exec", "resume", "--ignore-user-config",
                                "--skip-git-repo-check",
                                "--disable", "apps", "--disable", "multi_agent",
                                "-c", 'sandbox_mode="workspace-write"',
                                "-c", 'approval_policy="never"',
                            ]
                        elif workdir is not None:
                            args = [
                                "exec", "resume", "--ignore-user-config",
                                "--skip-git-repo-check",
                                "--disable", "apps", "--disable", "multi_agent",
                                "-c", 'sandbox_mode="read-only"',
                                "-c", 'web_search="disabled"', "-c", 'approval_policy="never"',
                            ]
                        else:
                            args = [
                                "exec", "resume", "--ignore-user-config",
                                "--skip-git-repo-check",
                                "--disable", "shell_tool", "--disable", "apps",
                                "--disable", "multi_agent",
                                "-c", 'sandbox_mode="read-only"',
                                "-c", 'web_search="disabled"', "-c", 'approval_policy="never"',
                            ]
                        if resolved_model:
                            args.extend(["-m", resolved_model])
                        if resolved_effort:
                            args.extend(["-c", f'model_reasoning_effort="{resolved_effort}"'])
                        args.extend(["-o", str(last), resume_id, "-"])
                        prompt = resume_prompt
                    else:
                        if mode == "run":
                            args = [
                                "exec", "--ignore-user-config", "-C", cwd,
                                "--skip-git-repo-check", "--sandbox", "workspace-write",
                                "--disable", "apps", "--disable", "multi_agent",
                                "-c", 'approval_policy="never"',
                            ]
                        elif workdir is not None:
                            args = [
                                "exec", "--ignore-user-config", "-C", cwd,
                                "--skip-git-repo-check", "--sandbox", "read-only",
                                "--disable", "apps", "--disable", "multi_agent",
                                "-c", 'web_search="disabled"', "-c", 'approval_policy="never"',
                            ]
                        else:
                            args = [
                                "exec", "--ignore-user-config", "-C", cwd,
                                "--skip-git-repo-check", "--sandbox", "read-only",
                                "--disable", "shell_tool", "--disable", "apps",
                                "--disable", "multi_agent", "-c", 'web_search="disabled"',
                                "-c", 'approval_policy="never"',
                            ]
                        if resolved_model:
                            args.extend(["-m", resolved_model])
                        if resolved_effort:
                            args.extend(["-c", f'model_reasoning_effort="{resolved_effort}"'])
                        args.extend(["-o", str(last), "-"])
                        prompt = guidance + "\n\n" + task
                else:
                    args = [
                        "--input-format", "stream-json",
                        "--output-format", "stream-json",
                        "--disable-slash-commands",
                        "--print-timeout", "0s",
                        "--settings", _agy_settings(mode, workdir is not None),
                    ]
                    if resume_id:
                        args[:0] = ["--resume", resume_id]
                    if mode == "run":
                        args.extend(["--sandbox", "--mode", "auto"])
                    if resolved_model:
                        args.extend(["--model", resolved_model])
                    if resolved_effort:
                        args.extend(["--effort", resolved_effort])
                    agy_content = resume_prompt if resume_id else (guidance + "\n\n" + task)
                    prompt = json.dumps(
                        {"event": "user", "message": {"content": agy_content}},
                        ensure_ascii=False,
                    ) + "\n"

                async def probe_agy_model():
                    found = await _resolve_agy_active_model()
                    if found and not sink.actual_model:
                        base_record["model"] = found
                        sink.flush_live()

                def on_started():
                    nonlocal model_probe_task
                    if run_lock is not None:
                        run_lock.set_pgid(p.pid)
                    base_record["pgid"] = p.pid
                    sink.live_phase = "思考中…"
                    sink.flush_live()
                    _upsert_history(base_record)
                    if target == "antigravity" and not effective_initial_model:
                        model_probe_task = asyncio.create_task(probe_agy_model())

                stdin_bytes = prompt.encode("utf-8")
                # Inherit the flock across spawn until the parent has recorded the pgid.
                p = await asyncio.create_subprocess_exec(
                    str(CLI / BINARIES[target]), *args, cwd=cwd, env=env, start_new_session=True,
                    pass_fds=(run_lock.fd,) if run_lock is not None else (),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                await _run_process_with_watchdog(
                    p, stdin_bytes, target=target, workdir=workdir, sink=sink, ctx=ctx, on_started=on_started,
                )

                if sink.line_truncated and (
                    (target == "claude" and sink.claude_result is None)
                    or (target == "antigravity" and sink.agy_result is None)
                    or (target == "codex" and (not last.exists() or not last.stat().st_size))
                ):
                    raise RuntimeError("返回正文过大超出单行限制（若为改文件任务，改动可能已落盘，请核对 git diff）")
                if p.returncode:
                    raise RuntimeError(_classify_failure(target, p.returncode, sink.diag_tail, resolved_model))

                if target == "claude":
                    if not sink.claude_result:
                        raise RuntimeError("claude 未返回有效结果。请核对该客户端的订阅、登录、额度和服务状态。")
                    if sink.claude_result["is_error"]:
                        raise RuntimeError(_classify_failure(target, 1, sink.diag_tail, resolved_model))
                    answer = sink.claude_result["result"].strip()
                elif target == "codex":
                    if last.exists():
                        answer = _read_codex_answer(last)
                    else:
                        answer = ""
                else:
                    if not sink.agy_result:
                        raise RuntimeError("antigravity 未返回有效结果。请核对该客户端的订阅、登录、额度和服务状态。")
                    if sink.agy_result["status"] != "SUCCESS":
                        err_hint = sink.agy_result.get("error", "")
                        if err_hint:
                            sink.diag_tail.append(err_hint)
                        raise RuntimeError(_classify_failure(target, 1, sink.diag_tail, resolved_model))
                    answer = sink.agy_result["response"].strip()

                if not answer:
                    raise RuntimeError(f"{target} 未返回正文。")

                shown_model = sink.actual_model or base_record["model"]
                shown_effort = sink.actual_effort or resolved_effort or "CLI默认"
                elapsed_str = _format_duration(time.monotonic() - start_ts)
                final_session_id = resume_id or sink.session_id
                session_saved = False
                if final_session_id:
                    session_saved = _record_session(
                        final_session_id, target=target, workdir=canon_workdir,
                        turns=session_turn, last_status="done", scratch_dir=scratch_dir_str,
                    )
                turn_part = f" | 续聊第{session_turn}轮" if session_turn > 1 else ""
                session_part = f" | session={final_session_id}" if (final_session_id and session_saved) else ""
                receipt_line = f"[协作回执] target={target} | model={shown_model} | effort={shown_effort} | 耗时={elapsed_str}{turn_part}{session_part}"
                receipt = f"\n\n---\n{receipt_line}"
                final_trace = list(sink.trace)
                total_steps = max(sink.trace_total, len(final_trace))
                if final_trace:
                    shown_steps = final_trace[-8:]
                    omitted = max(0, total_steps - len(shown_steps))
                    step_lines = ([f"…（省略前 {omitted} 步）"] if omitted > 0 else []) + shown_steps
                    plain_trace_block = (
                        f"\n\n---\n[协作过程 · 共 {total_steps} 步]\n"
                        + "\n".join(step_lines)
                        + f"\n{receipt_line}"
                    )
                else:
                    plain_trace_block = receipt
                record = {
                    **base_record,
                    "status": "done",
                    "model": shown_model,
                    "effort": shown_effort,
                    "elapsed": elapsed_str,
                    "sessionId": final_session_id if session_saved else "",
                    "sessionTurn": session_turn,
                    "finishedAt": _utc_now_iso(),
                    "trace": final_trace,
                    "answer": answer,
                    "fullText": answer + receipt,
                    "plainText": answer + plain_trace_block,
                }
                terminal_saved = _upsert_history({k: v for k, v in record.items() if k not in ("fullText", "plainText")})
                return record
        except BaseException as exc:
            canceled = isinstance(exc, asyncio.CancelledError)
            elapsed_str = _format_duration(time.monotonic() - start_ts)
            err_sid = resume_id or sink.session_id or base_record.get("sessionId") or ""
            if err_sid:
                base_record["sessionId"] = err_sid
                _record_session(
                    err_sid, target=target, workdir=canon_workdir,
                    turns=None, last_status=("canceled" if canceled else "error"), scratch_dir=scratch_dir_str,
                )
            terminal_saved = _upsert_history({
                **base_record,
                "status": "canceled" if canceled else "error",
                "trace": list(sink.trace),
                "model": sink.actual_model or base_record["model"],
                "effort": sink.actual_effort or base_record["effort"],
                "elapsed": elapsed_str,
                "finishedAt": _utc_now_iso(),
                "error": str(exc) or ("任务已取消" if canceled else type(exc).__name__),
            })
            raise
        finally:
            if model_probe_task is not None:
                if not model_probe_task.done():
                    model_probe_task.cancel()
                with CancelScope(shield=True):
                    await asyncio.gather(model_probe_task, return_exceptions=True)
            if terminal_saved:
                _remove_live_snapshot(event_id)


async def delegate_detail(
    target: str,
    task: str,
    *,
    host: str = "",
    mode: str = "ask",
    workdir: str = "",
    model: str = "",
    effort: str = "",
    session_id: str = "",
    ctx: Context | None = None,
) -> dict:
    if not task.strip():
        raise ValueError("请同时提供任务说明。")
    resolved = _resolve_workdir(workdir, required=(mode == "run"))
    async with _get_semaphore():
        if mode == "run":
            assert resolved is not None
            with _workdir_lock(resolved) as run_lock:
                return await _exec_peer(
                    target, task, mode, resolved, host=host, model=model, effort=effort,
                    session_id=session_id, ctx=ctx, run_lock=run_lock,
                )
        return await _exec_peer(
            target, task, mode, resolved, host=host, model=model, effort=effort,
            session_id=session_id, ctx=ctx,
        )


async def delegate(
    target: str,
    task: str,
    *,
    host: str = "",
    mode: str = "ask",
    workdir: str = "",
    model: str = "",
    effort: str = "",
    session_id: str = "",
    ctx: Context | None = None,
) -> str:
    detail = await delegate_detail(
        target, task, host=host, mode=mode, workdir=workdir, model=model, effort=effort,
        session_id=session_id, ctx=ctx,
    )
    return detail["fullText"]


def _card_structured(detail: dict) -> dict:
    return {
        "view": "card",
        "id": detail.get("id", ""),
        "status": detail.get("status", "done"),
        "host": detail.get("host", ""),
        "target": detail.get("target", ""),
        "mode": detail.get("mode", "ask"),
        "workdir": detail.get("workdir", ""),
        "model": detail.get("model", ""),
        "effort": detail.get("effort", ""),
        "elapsed": detail.get("elapsed", ""),
        "sessionId": detail.get("sessionId", ""),
        "sessionTurn": detail.get("sessionTurn", 1),
        "startedAt": detail.get("startedAt", ""),
        "finishedAt": detail.get("finishedAt", ""),
        "task": _bounded_field(str(detail.get("task") or ""), MAX_UI_FIELD),
        "trace": list(detail.get("trace") or [])[:MAX_TRACE_STEPS],
        "answer": _bounded_field(str(detail.get("answer") or ""), MAX_UI_FIELD),
        "error": _bounded_field(str(detail.get("error") or ""), MAX_UI_FIELD),
    }


def _client_renders_app(ctx: Context | None) -> bool:
    """Whether the connected client declared MCP Apps (SEP-1865) support when it initialized.

    Terminal clients such as Claude Code CLI do not declare it and would otherwise surface the
    card's structuredContent as raw JSON instead of the plain-text trace and receipt.
    """
    try:
        params = ctx.session.client_params if ctx is not None else None
    except Exception:
        return False
    if params is None:
        return False
    caps = params.capabilities
    extensions = (caps.model_extra or {}).get("extensions") or {}
    ui = extensions.get(UI_EXTENSION) if isinstance(extensions, dict) else None
    if ui is None:
        ui = (caps.experimental or {}).get(UI_EXTENSION)
    if not isinstance(ui, dict):
        return False
    return "mimeTypes" not in ui or UI_MIME in (ui.get("mimeTypes") or [])


def _local_hm(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%m-%d %H:%M")
    except (TypeError, ValueError):
        return ""


def _items_plain_text(summary: str, items: list[dict]) -> str:
    lines = [summary]
    for it in items:
        head = " ".join(x for x in (
            _local_hm(str(it.get("startedAt") or "")),
            f"{it.get('host', '')}→{it.get('target', '')}",
            str(it.get("mode") or ""),
            str(it.get("status") or ""),
            str(it.get("elapsed") or ""),
        ) if x)
        task = " ".join(str(it.get("task") or "").split())[:120]
        reply = " ".join(str(it.get("answer") or it.get("error") or "").split())[:300]
        lines += ["", head, f"  问：{task}"] + ([f"  答：{reply}"] if reply else [])
    return "\n".join(lines)


def serve(host: str):
    srv = FastMCP(
        "workbench-peers",
        instructions=(
            "三方实战协作 MCP：ask_* 用于只读参谋、架构讨论与代码校对（传 workdir 可直接读真实项目，不改文件）；"
            "run_* 用于在指定项目目录 workdir 内实际修改代码/前端并运行沙箱测试，完成后由主窗口核对 git diff 验收。"
            "支持多轮续聊（session_id）：当用户在同一个话题上继续追问、要求对方接着上次审查或改动继续完善时，传入上一轮 [协作回执] 中的 session 值（或传 'last' 续接同目录该协作者最近一轮）；"
            "换新话题、做独立盲审或全新测试时，请留空 session_id 开启干净新会话，避免旧上下文串味。"
            "默认分工偏好：代码审查、边界排查、并发与 diff 校对优先派 codex（ask_codex）处理；若当前已在 codex 窗口内，则改派 claude 或 antigravity 交叉复核。"
            "支持可选 model 与 effort 参数（不传则自动跟随用户本机常用模型）；不限总时长，连续 30 分钟无输出且无文件变化才静默超时终止。"
        ),
    )

    server_host = host
    use_mcp_app = APP_HTML_PATH.exists()
    if use_mcp_app:
        @srv.resource(
            APP_URI,
            name="AI 协作过程卡片",
            mime_type="text/html;profile=mcp-app",
            meta={"ui": {"prefersBorder": False}},
        )
        def peer_app_html() -> str:
            html = APP_HTML_PATH.read_text(encoding="utf-8")
            inject = f"<script>window.__PEERS_HOST__={json.dumps(host)};</script>"
            return html.replace("<head>", "<head>\n" + inject, 1)

        async def open_peer_history(limit: int = 40, ctx: Context | None = None) -> CallToolResult:
            items = _load_history(limit)
            summary = f"已加载最近 {len(items)} 条三方 AI 协作记录。"
            if not _client_renders_app(ctx):
                return CallToolResult(content=[TextContent(type="text", text=_items_plain_text(summary, items))])
            return CallToolResult(
                content=[TextContent(type="text", text=summary)],
                structuredContent={"view": "history", "items": items},
            )

        async def app_list_history(limit: int = 60) -> CallToolResult:
            items = _load_history(limit)
            return CallToolResult(
                content=[TextContent(type="text", text=f"{len(items)} items")],
                structuredContent={"view": "history", "items": items},
            )

        def _load_thread_items(workdir: str = "", limit: int = 8) -> list[dict]:
            # Load full bounded history (newest-first) and merge active live snapshots by ID
            # so a long-running task is never pushed off the card by other projects' runs.
            history = _load_history(MAX_HISTORY_ITEMS, include_live_only=True)
            target_path = _canonical_path(Path(workdir.strip()).expanduser()) if workdir.strip() else None
            if target_path is not None:
                filtered = []
                for it in history:
                    w = str(it.get("workdir") or "").strip()
                    if not w:
                        continue
                    it_path = _canonical_path(Path(w))
                    if it_path == target_path or it_path.is_relative_to(target_path):
                        filtered.append(it)
            else:
                filtered = history
            cap = max(1, min(limit, 20))
            running_ids = {id(it) for it in filtered if it.get("status") == "running"}
            keep_ids = set(running_ids)
            rem = max(0, cap - len(running_ids))
            for it in filtered:
                if id(it) not in keep_ids and rem > 0:
                    keep_ids.add(id(it))
                    rem -= 1
            # filtered is newest-first in exact history order; reverse to oldest-first without same-second inversions.
            selected = [it for it in reversed(filtered) if id(it) in keep_ids]
            return selected

        async def watch_peer_card(workdir: str = "", limit: int = 6, ctx: Context | None = None) -> CallToolResult:
            thread = _load_thread_items(workdir, limit)
            running = sum(1 for x in thread if x.get("status") == "running")
            if not _client_renders_app(ctx):
                summary = f"当前界面不显示卡片，以下为文字版协作过程（共 {len(thread)} 轮，{running} 个进行中）。"
                return CallToolResult(content=[TextContent(type="text", text=_items_plain_text(summary, thread))])
            summary = f"已挂载多段协作过程卡片（共 {len(thread)} 轮，{running} 个进行中）。"
            return CallToolResult(
                content=[TextContent(type="text", text=summary)],
                structuredContent={"view": "thread", "workdir": workdir, "items": thread},
            )

        async def app_get_thread(workdir: str = "", limit: int = 6) -> CallToolResult:
            thread = _load_thread_items(workdir, limit)
            return CallToolResult(
                content=[TextContent(type="text", text="thread")],
                structuredContent={"view": "thread", "workdir": workdir, "items": thread},
            )

        async def app_get_live(
            task: str = "", workdir: str = "", task_prefix: str = "", target: str = "",
            mode: str = "", host: str = "", taskHash: str = "",
        ) -> CallToolResult:
            live = _load_live_snapshots(require_pgid=True)
            matched = _match_live(live, task=task, workdir=workdir, task_prefix=task_prefix,
                                  target=target, mode=mode, host=host or server_host, task_hash=taskHash)
            return CallToolResult(
                content=[TextContent(type="text", text="live")],
                structuredContent={"live": matched, "activeCount": len(live)},
            )

        srv.tool(
            name="watch_peer_card",
            title="协作过程卡片",
            description="立即在当前聊天窗口挂载紧凑的纸飞机多段协作过程卡片（支持后台长任务实时流动，不受 3 分钟 MCP 超时限制）。可选按 workdir 筛选同一项目的多轮连续对话。",
            meta=INLINE_META,
            structured_output=False,
        )(watch_peer_card)
        srv.tool(
            name="app_get_thread",
            description="App 内部刷新多段连续协作过程卡片。",
            meta=APP_ONLY_META,
            structured_output=False,
        )(app_get_thread)
        srv.tool(
            name="open_peer_history",
            title="AI 协作记录",
            description="打开三方 AI 协作历史时间线面板（展示 Antigravity、Claude、Codex 之间的问答与执行记录）。",
            meta=PANE_META,
            structured_output=False,
        )(open_peer_history)
        srv.tool(
            name="app_list_history",
            description="App 内部刷新协作历史列表。",
            meta=APP_ONLY_META,
            structured_output=False,
        )(app_list_history)
        srv.tool(
            name="app_get_live",
            description="按 target、mode、host、workdir 和任务正文或 taskHash 匹配存活快照。缺少 target 或匹配不唯一时 live 为空。",
            meta=APP_ONLY_META,
            structured_output=False,
        )(app_get_live)

    def register(target: str):
        async def _call(mode: str, task: str, workdir: str, model: str, effort: str, session_id: str, ctx: Context | None):
            if not (use_mcp_app and _client_renders_app(ctx)):
                detail = await delegate_detail(
                    target, task, host=host, mode=mode, workdir=workdir, model=model, effort=effort,
                    session_id=session_id, ctx=ctx,
                )
                return detail["plainText"]
            try:
                detail = await delegate_detail(
                    target, task, host=host, mode=mode, workdir=workdir, model=model, effort=effort,
                    session_id=session_id, ctx=ctx,
                )
                text_out = detail["fullText"] if host == "antigravity" else detail["plainText"]
                return CallToolResult(
                    content=[TextContent(type="text", text=text_out)],
                    structuredContent=_card_structured(detail),
                )
            except Exception as exc:
                err_card = {
                    "view": "card",
                    "status": "error",
                    "host": host,
                    "target": target,
                    "mode": mode,
                    "workdir": workdir,
                    "task": _bounded_field(task, MAX_UI_FIELD),
                    "error": _bounded_field(str(exc), MAX_UI_FIELD),
                }
                return CallToolResult(
                    content=[TextContent(type="text", text=str(exc))],
                    structuredContent=err_card,
                    isError=True,
                )

        async def ask(
            task: str,
            workdir: str = "",
            model: str = "",
            effort: str = "",
            session_id: str = "",
            ctx: Context | None = None,
        ):
            return await _call("ask", task, workdir, model, effort, session_id, ctx)

        async def run(
            task: str,
            workdir: str,
            model: str = "",
            effort: str = "",
            session_id: str = "",
            ctx: Context | None = None,
        ):
            return await _call("run", task, workdir, model, effort, session_id, ctx)

        tool_meta = INLINE_META if use_mcp_app else None
        srv.tool(
            name="ask_" + target,
            description=(
                f"请 {target} 只读参谋、讨论架构、审稿或校对改动。可选传 workdir 读真实代码、可选传 model/effort/session_id；"
                "同一话题追问或复核时传上一轮回执里的 session_id（或 'last'）保持上下文续聊，新话题/独立测试留空开新会话。"
                "不传 model/effort 时自动跟随用户本机常用模型，也可按无版本号系列临时切换"
                "（如 codex: a/astra/s/sol，claude: opus/sonnet，antigravity: neon/neon-xhigh/flash）。"
                "不限总时长，连续 30 分钟无进展静默超时。"
            ),
            meta=tool_meta,
            structured_output=False if use_mcp_app else None,
        )(ask)
        srv.tool(
            name="run_" + target,
            description=(
                f"派 {target} 进入指定项目目录 workdir 动手执行：读写目录内代码/前端并运行沙箱构建或测试，"
                "返回执行摘要与模型回执。同一项目同一话题继续修改（如按上一轮审出的问题直接动手修）时可传上一轮 session_id（或 'last'）保留上下文，新任务留空开新会话。"
                "不传 model/effort 时自动跟随用户本机常用模型，也可按无版本号系列临时切换"
                "（如 codex: s/sol/a/astra，claude: opus/sonnet，antigravity: neon/flash）。"
                "不限总时长，连续 30 分钟无输出且无文件变化才静默超时终止。"
            ),
            meta=tool_meta,
            structured_output=False if use_mcp_app else None,
        )(run)

    for target in ROUTES[host]:
        register(target)
    srv.run()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("host", choices=ROUTES)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--ask", choices=tuple(BINARIES), help="只读参谋：从标准输入读取任务并返回正文")
    group.add_argument("--run", choices=tuple(BINARIES), help="动手执行：从标准输入读取任务并在 --workdir 内执行")
    parser.add_argument("--workdir", default="", help="项目目录路径（--ask 可选，--run 必填）")
    parser.add_argument("--model", default="", help="可选模型名或无版本号系列别名（如 a/astra、s/sol、opus、sonnet、neon、flash；不传则自动跟随本机常用模型）")
    parser.add_argument("--effort", default="", help="可选思考力度（low/medium/high/xhigh/max，codex 还支持 ultra）")
    parser.add_argument("--session-id", default="", help="可选续聊会话 ID（或 'last' 续接同目录该协作者最近一轮；留空开新会话）")
    ns = parser.parse_args()
    if ns.ask or ns.run:
        import sys
        target = ns.ask or ns.run
        mode = "run" if ns.run else "ask"
        if target not in ROUTES[ns.host]:
            parser.error("该入口不支持此方向")
        print(
            asyncio.run(
                delegate(
                    target,
                    sys.stdin.read(),
                    host=ns.host,
                    mode=mode,
                    workdir=ns.workdir,
                    model=ns.model,
                    effort=ns.effort,
                    session_id=ns.session_id,
                )
            )
        )
    else:
        serve(ns.host)
