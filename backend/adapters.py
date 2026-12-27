"""FA PiAdapter — dsh executor/dsh.ts + app/sessions.ts 投递的 FA 版。

dsh 的 DshExecutor：每 Ticket 一个独立 cwd、固定 argv、超时杀进程组、
续问用真实 sessionID 以 --session 恢复同一 worker session、绝不改绑。

FA 的 pi 版：
    pi -p --session-id <fa-task-NNNN> [--session-dir <task_dir>] -- <text>

同 session-id 再次调用即续接同一会话（pi 的 --session-id 语义：使用当前目录
已存在该 ID 的会话，否则创建）。每任务独立 cwd，互不污染。
"""
from __future__ import annotations

import json
import tempfile
import runtime_policy
import runtime_protocols
import cc_switch
import model_catalog
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional

RUNTIME_META: dict[str, dict[str, str]] = {
    "codex":      {"id": "codex",      "name": "Codex",       "desc": "工程实现、长程调试与单测验证", "bin": "codex",      "group": "core"},
    "claude":     {"id": "claude",     "name": "Claude Code", "desc": "复杂代码理解与多文件重构",     "bin": "claude",     "group": "core"},
    "dsh":        {"id": "dsh",        "name": "DSH",         "desc": "本地 DeepSeek Harness 执行器", "bin": "dsh",        "group": "core"},
    "pi":         {"id": "pi",         "name": "Pi",          "desc": "轻量多模型日常事务执行器",     "bin": "pi",         "group": "core"},
    "opencode":   {"id": "opencode",   "name": "OpenCode",    "desc": "开源终端编码智能体",           "bin": "opencode",   "group": "extra"},
    "gemini":     {"id": "gemini",     "name": "Gemini CLI",  "desc": "Google Gemini 命令行智能体",   "bin": "gemini",     "group": "extra"},
    "antigravity": {"id": "antigravity", "name": "Antigravity", "desc": "使用本机 Antigravity 账号和模型", "bin": "agy", "group": "extra"},
    "aider":      {"id": "aider",      "name": "Aider",       "desc": "Git 结对编程 CLI",             "bin": "aider",      "group": "extra"},
    "gh":         {"id": "gh",         "name": "GitHub CLI",  "desc": "GitHub PR / Issue 触发器工具", "bin": "gh",         "group": "extra"},
}

AGENT_RUNTIMES = ("pi", "claude", "codex", "dsh", "gemini", "opencode", "aider", "antigravity")
_RUNTIME_ORDER = ("codex", "claude", "dsh", "pi", "opencode", "gemini", "aider", "antigravity", "gh")
_probe_cache: dict[str, dict] = {}
_probe_last_at: float = 0.0
_probe_lock = threading.Lock()


_CODEX_BUNDLE = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"


@lru_cache(maxsize=4)
def _codex_starts(binary: str, minute: int) -> bool:
    """按分钟缓存启动检查，避免每次读取运行时列表都拉起 CLI。"""
    try:
        return subprocess.run([binary, "--version"], stdin=subprocess.DEVNULL, timeout=2,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _is_ide_launcher(path: str) -> bool:
    return os.path.realpath(path).endswith(("/app/bin/antigravity", "/app/bin/antigravity-ide"))


def _find_binary(name: str) -> Optional[str]:
    found = shutil.which(name)
    if name == "agy":
        # An old macOS IDE launcher also used the name agy. It cannot speak ACP.
        local = os.path.expanduser("~/.fa/runtimes/antigravity/agy")
        if os.path.isfile(local) and os.access(local, os.X_OK) and not _is_ide_launcher(local):
            return local
        if found and _is_ide_launcher(found):
            found = None
    if found:
        # macOS 桌面启动器只给系统 PATH。Homebrew 的 npm 启动脚本可能存在但缺平台二进制。
        # 只在派发前检查启动能力，绝不在任务失败后换 CLI 重跑。
        if (name == "codex" and found in ("/opt/homebrew/bin/codex", "/usr/local/bin/codex")
                and os.path.isfile(_CODEX_BUNDLE) and os.access(_CODEX_BUNDLE, os.X_OK)
                and not _codex_starts(found, int(time.monotonic() // 60))):
            return _CODEX_BUNDLE
        return found
    candidates = [
        os.path.expanduser(f"~/.local/bin/{name}"),
        os.path.expanduser(f"~/.npm-global/bin/{name}"),
        os.path.expanduser(f"~/bin/{name}"),
        f"/opt/homebrew/bin/{name}",
        f"/usr/local/bin/{name}",
    ]
    if name == "codex":
        candidates.append(_CODEX_BUNDLE)
    if name == "opencode":
        candidates.extend([os.path.expanduser("~/.opencode/bin/opencode"),
                           "/Applications/OpenCode.app/Contents/Resources/opencode-cli"])
    for cand in candidates:
        if name == "agy" and _is_ide_launcher(cand):
            continue
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


_PACKAGED_PI = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "runtimes", "pi", "pi"))


def bundled_pi() -> Optional[str]:
    if os.path.isfile(_PACKAGED_PI) and os.access(_PACKAGED_PI, os.X_OK):
        return _PACKAGED_PI
    return None


def resolve_runtime_bin(runtime: str) -> Optional[str]:
    meta = RUNTIME_META.get((runtime or "pi").strip().lower())
    if not meta:
        return None
    return _find_binary(meta["bin"]) or (bundled_pi() if meta["bin"] == "pi" else None)


def _check_runtime_auth(rid: str) -> tuple[bool, str]:
    home = os.path.expanduser("~")
    if rid == "codex":
        for p in (os.path.join(home, ".codex", "auth.json"), os.path.join(home, ".codex", "config.toml")):
            if os.path.isfile(p) and os.path.getsize(p) > 2:
                return True, f"已检测到 {os.path.basename(p)}"
        if os.environ.get("OPENAI_API_KEY") or os.environ.get("CODEX_API_KEY"):
            return True, "已配置环境变量密钥"
        return False, "未检测到 ~/.codex 登录配置"
    if rid == "claude":
        for p in (
            os.path.join(home, ".claude", ".credentials.json"),
            os.path.join(home, ".claude", "settings.json"),
            os.path.join(home, ".claude.json"),
        ):
            if os.path.isfile(p) and os.path.getsize(p) > 2:
                return True, f"已检测到 {os.path.basename(p)}"
        if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
            return True, "已配置环境变量密钥"
        return False, "未检测到 ~/.claude 登录配置"
    if rid == "dsh":
        if os.path.isdir(os.path.join(home, ".dsh")):
            return True, "已检测到 ~/.dsh 配置"
        return False, "未检测到 ~/.dsh 目录"
    if rid == "pi":
        if os.path.isdir(os.path.join(home, ".pi")) or os.environ.get("OPENAI_API_KEY") or os.environ.get("DEEPSEEK_API_KEY"):
            return True, "本地配置就绪"
        return True, "默认本地可用"
    if rid == "antigravity":
        # Never read credentials or start interactive login during runtime discovery.
        # The CLI verifies the signed-in account when opening an ACP session.
        try:
            with os.scandir(os.path.join(home, ".gemini", "antigravity-cli")) as entries:
                if any(entries):
                    return True, "使用本机 Antigravity 配置，执行时验证登录"
        except OSError:
            pass
        return False, "请在终端运行 agy login 登录 Antigravity"
    if rid == "gh":
        if os.path.isfile(os.path.join(home, ".config", "gh", "hosts.yml")) or os.environ.get("GH_TOKEN"):
            return True, "已登录 GitHub"
        return False, "请运行 gh auth login"
    return True, "CLI 已安装"


def _probe_timeout(rid: str) -> float:
    # agy 1.5 can take over two seconds to report its version on macOS.
    return 6.0 if rid == "antigravity" else 2.0


def _agy_login_status(cli_path: str) -> tuple[str, str]:
    # The command prints the account identity. Only keep the exit status.
    try:
        result = subprocess.run([cli_path, "login", "--status"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env=runtime_policy.native_environment(os.environ),
                                timeout=_probe_timeout("antigravity"))
    except (OSError, subprocess.TimeoutExpired):
        return "needs_auth", "无法检查 Antigravity 登录状态，请稍后重新检测"
    if result.returncode == 0:
        return "ready", "Antigravity CLI 已登录"
    if result.returncode == 1:
        return "needs_auth", "请在终端运行 agy login 登录 Antigravity，然后重新检测"
    return "needs_auth", "无法检查登录状态，请确认 agy 支持 login --status"


def _probe_one_runtime(rid: str, deep: bool = True) -> dict:
    meta = RUNTIME_META[rid]
    t0 = time.monotonic()
    cli_path = resolve_runtime_bin(rid)
    builtin = rid == "pi" and cli_path == _PACKAGED_PI
    version = ""
    if cli_path and deep:
        try:
            proc = subprocess.run(
                [cli_path, "--version"],
                capture_output=True,
                text=True,
                timeout=_probe_timeout(rid),
                env=runtime_policy.native_environment(os.environ) if rid in runtime_policy.NATIVE_ONLY else None,
            )
            raw = (proc.stdout or proc.stderr or "").strip().splitlines()
            if raw and (rid not in runtime_policy.NATIVE_ONLY or proc.returncode == 0):
                version = raw[0].strip()[:48]
        except Exception:
            version = ""
    if not cli_path:
        status = "missing"
        auth_ok = False
        auth_note = f"未在 PATH 中找到 {meta['bin']}"
    elif rid in runtime_policy.NATIVE_ONLY and deep and not version:
        status = "needs_auth"
        auth_note = "无法启动 agy，请检查 Antigravity CLI 是否可用"
    elif rid == "antigravity" and deep:
        status, auth_note = _agy_login_status(cli_path)
    elif builtin:
        policy = runtime_policy.for_dispatch()
        ready = any(c["agent"] == "pi" and c["status"] == "ok"
                    for v in policy["profiles"] for c in runtime_policy._checks(v))
        status = "ready" if ready else "needs_auth"
        auth_note = "已验证模型接口" if ready else "请在下方检测 API Key 并绑定模型档位"
    else:
        auth_ok, auth_note = _check_runtime_auth(rid)
        status = "ready" if auth_ok else "needs_auth"
    latency_ms = int((time.monotonic() - t0) * 1000)
    return {
        "id": rid,
        "kind": "agent" if rid in AGENT_RUNTIMES else "tool",
        "name": "FA Agent · Pi" if builtin else meta["name"],
        "builtin": builtin,
        "desc": meta["desc"],
        "group": meta["group"],
        "bin": meta["bin"],
        "available": bool(cli_path),
        "ready": status == "ready",
        "status": status,  # ready | needs_auth | missing
        "authNote": auth_note,
        "cli": cli_path or "",
        "version": version,
        "latencyMs": latency_ms,
        "checkedAt": time.time(),
    }


def probe_all_runtimes(only_id: Optional[str] = None, deep: bool = True) -> dict:
    """并发检测本机所有 Agent Runtime（含版本、路径与登录态）。"""
    global _probe_last_at
    ids = [only_id] if (only_id and only_id in RUNTIME_META) else list(_RUNTIME_ORDER)
    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(ids)))) as pool:
        futs = {rid: pool.submit(_probe_one_runtime, rid, deep) for rid in ids}
        for rid, fut in futs.items():
            try:
                checks = 2 if rid == "antigravity" and deep else 1
                results[rid] = fut.result(timeout=checks * _probe_timeout(rid) + 1.0)
            except Exception as exc:
                meta = RUNTIME_META[rid]
                results[rid] = {
                    "id": rid, "name": meta["name"], "desc": meta["desc"],
                    "group": meta["group"], "bin": meta["bin"],
                    "kind": "agent" if rid in AGENT_RUNTIMES else "tool",
                    "available": False, "ready": False, "status": "missing",
                    "authNote": str(exc)[:60], "cli": "", "version": "",
                    "latencyMs": 0, "checkedAt": time.time(),
                }
    with _probe_lock:
        # A quick inventory must not turn an explicit failed login check back
        # into a success just because the CLI has created a log directory.
        old = _probe_cache.get("antigravity")
        current = results.get("antigravity")
        if not deep and old and current and current["cli"] == old["cli"] and old["status"] == "needs_auth":
            results["antigravity"] = old
        _probe_cache.update(results)
        _probe_last_at = time.time()
        ordered = [
            _probe_cache[rid] for rid in _RUNTIME_ORDER if rid in _probe_cache
        ]
        # Fill any uncached items quickly
        for rid in _RUNTIME_ORDER:
            if rid not in _probe_cache:
                item = _probe_one_runtime(rid, deep=False)
                _probe_cache[rid] = item
                ordered.append(item)
        ordered = [_probe_cache[rid] for rid in _RUNTIME_ORDER]
    ready_cnt = sum(1 for x in ordered if x["status"] == "ready")
    installed_cnt = sum(1 for x in ordered if x["available"])
    return {
        "runtimes": ordered,
        "summary": {
            "total": len(ordered),
            "installed": installed_cnt,
            "ready": ready_cnt,
            "checkedAt": _probe_last_at,
        },
    }


def detect_runtimes() -> list[dict]:
    """任务执行器列表，保留未安装状态，排除仅供触发器使用的工具。"""
    probed = {r["id"]: r for r in probe_all_runtimes(deep=False)["runtimes"]}
    return [probed[rid] for rid in AGENT_RUNTIMES if rid in probed]


@dataclass
class PiResult:
    ok: bool
    output: str
    cwd: str = ""
    actual_model: str = ""


def default_out_base() -> str:
    return os.path.join(os.path.expanduser("~"), "Documents", "Final Agent 结果")


def out_base() -> str:
    """产物根目录：测试用 FA_OUT_DIR 指到临时目录，正常就是 ~/Documents/Final Agent 结果。"""
    return os.environ.get("FA_OUT_DIR") or default_out_base()


def task_workspace(task_id: str) -> str:
    """产物目录固定落在 ~/Documents/Final Agent 结果/<task-id>。

    以前用 mkdtemp：系统会清临时目录，右栏刚给出的路径、以及「打开」「在 Finder 中显示」
    第二天全是死链。产物是给人用的东西，就得放在人找得到、也留得住的地方。
    """
    path = os.path.join(out_base(), task_id or "adhoc")
    os.makedirs(path, exist_ok=True)
    return path


# 打开 app 就会看到的那份样例数据。以前它只是 index.html 里写死的一张表，
# 点「打开」「在 Finder 中显示」无处可去，于是那两个图标干脆没有。
# 给它一份真文件，图标点了就有东西。
DEMO_NAME = "运营数据.csv"
DEMO_CSV = """渠道,新增用户,转化率,收入
搜索推荐,486,5.6%,128400
新品专题,352,5.1%,86200
自然流量,268,3.8%,42900
社群,112,4.4%,19600
外部投放,62,2.9%,10400
"""


def demo_file() -> str:
    """样例文件的绝对路径；不存在就按页面里那张表写一份。"""
    d = task_workspace("demo")
    path = os.path.join(d, DEMO_NAME)
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(DEMO_CSV)
    return path


# pi `--mode json` 会话事件类型（见 pi docs json.md）。只认这些才算「pi 事件流」；
# 其它行（含未知 JSON / 纯文本）不当 pi 事件，legacy 输出走原样回退。
_PI_EVENT_TYPES = frozenset({
    "session", "agent_start", "agent_end", "agent_settled",
    "turn_start", "turn_end", "message_start", "message_update", "message_end",
    "tool_execution_start", "tool_execution_update", "tool_execution_end",
    "queue_update", "entry_appended", "session_info_changed", "thinking_level_changed",
    "compaction_start", "compaction_end", "auto_retry_start", "auto_retry_end",
    "summarization_retry_scheduled", "summarization_retry_attempt_start",
    "summarization_retry_finished", "bash_execution_update", "extension_error",
})


def _opencode_headless(env, argv, model):
    """Apply to FA's non-interactive child only, never the user's native session."""
    inline = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
    if not isinstance(inline, dict):
        raise ValueError()
    permissions = inline.get("permission", {})
    if isinstance(permissions, str):
        permissions = {"*": permissions}
    if not isinstance(permissions, dict):
        raise ValueError()
    # 2.x can read outside the workspace by default. Keep explicit rules.
    if "*" not in permissions:
        permissions.setdefault("external_directory", "ask")
    # OpenCode applies the last matching permission. Keep other rules, including
    # restrictions on file and shell access. No user can answer a native dialog.
    for tool in ("question", "plan_enter", "plan_exit"):
        permissions.pop(tool, None)
        permissions[tool] = "deny"
    inline["permission"] = permissions
    if model:
        # --model only sets the main model. Also bind the title and summary.
        selected = argv[argv.index("--model") + 1]
        inline.update(model=selected, small_model=selected)
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(inline)
    # 1.x needs the log bus for permission.asked. Both versions default to
    # info, but their explicit log-level flags require different casing.
    argv[2:2] = ["--print-logs"]


def _drain(stream, parts: list, opencode=None, blocked=None) -> None:
    """把一个管道读空（独立线程用），避免子进程因缓冲区满而阻塞。"""
    try:
        for chunk in stream:
            if opencode is not None and chunk.startswith("INFO "):
                # Never persist or forward INFO logs: they include the full prompt.
                event = re.fullmatch(r"INFO +\S+ \+\d+ms service=bus type=(permission|question)\.asked publishing\s*", chunk)
                if event and not blocked:
                    blocked.append(event[1])
                    _terminate_bounded(opencode, grace=1)
                continue
            parts.append(chunk)
    except (OSError, ValueError):
        pass
    finally:
        _close(stream)


def _close(stream) -> None:
    try:
        stream.close()
    except (OSError, ValueError):
        pass


def _kill_process_group(proc: subprocess.Popen) -> None:
    """杀掉自成进程组的子进程及其子孙（start_new_session → killpg(proc.pid, SIGKILL)），兜底 proc.kill。"""
    try:
        # Popen(start_new_session=True) → pgid == proc.pid；父进程已退出也照样能收割子孙。
        os.killpg(proc.pid, signal.SIGKILL)
        return
    except OSError:
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _signal_process_group(proc: subprocess.Popen, sig: int) -> bool:
    """向整个进程组发信号（start_new_session → pgid == proc.pid，父进程已退出、工具子进程残留也照样收）。

    POSIX-only：非 POSIX 返回 False（调用方回退到单进程 terminate/kill）。
    """
    if not hasattr(os, "killpg"):
        return False
    try:
        os.killpg(proc.pid, sig)
        return True
    except OSError:
        return False


def _process_group_alive(proc: subprocess.Popen) -> bool:
    """进程组是否仍有存活进程（killpg(pid, 0)：ESRCH = 组已空）。POSIX-only。"""
    if not hasattr(os, "killpg"):
        return False
    try:
        os.killpg(proc.pid, 0)
        return True
    except OSError:
        return False


def _bounded_wait(proc: subprocess.Popen, timeout: float) -> bool:
    """bounded 等待父进程退出；超时返回 False，OSError 视为已结束。"""
    try:
        proc.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        return False
    except OSError:
        return True


def _terminate_bounded(proc: subprocess.Popen, grace: float = 5.0, poll: float = 0.05) -> None:
    """进程组 TERM → bounded 等待 → 进程组 KILL（即使父进程已退出、工具子进程残留）。

    对齐 dsh 的 bounded TERM/KILL grace，但作用在整个进程组（start_new_session 生成的
    pgroup == proc.pid）。两个阶段均等待父进程退出和整个组清空。父进程已退出时，
    proc.wait() 会立即返回，不能证明持有管道的工具子进程也已退出。
    非 POSIX 平台退回原 stop 语义：单进程 terminate → wait(bounded)
    → kill → wait(bounded)。
    """
    if not hasattr(os, "killpg"):
        # 非 POSIX：退回原 stop 语义（只影响单进程，无法整组回收）。
        try:
            proc.terminate()
        except OSError:
            pass
        if _bounded_wait(proc, grace):
            return
        try:
            proc.kill()
        except OSError:
            pass
        _bounded_wait(proc, grace)
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        _signal_process_group(proc, sig)
        deadline = time.monotonic() + grace
        was_empty = False
        while True:
            # Darwin may report an empty group while the OS still reaps orphan
            # tool processes. Check again after one poll, within the same bound.
            empty = proc.poll() is not None and not _process_group_alive(proc)
            remaining = deadline - time.monotonic()
            if empty and (was_empty or remaining <= 0):
                return
            if remaining <= 0:
                break
            was_empty = empty
            time.sleep(min(poll, remaining))
    if _process_group_alive(proc):
        _signal_process_group(proc, signal.SIGKILL)


def _emit(on_delta, chunk: str) -> None:
    """安全回调：on_delta 自身异常不应中断排空/超时/停止。"""
    if on_delta is None:
        return
    try:
        on_delta(chunk)
    except Exception:
        pass


def _parse_event(line: str):
    """一行是 pi 事件 JSON 就返回 dict，否则 None（严格 JSONL：去空白后解析）。"""
    s = line.strip()
    if not s.startswith("{"):
        return None
    try:
        evt = json.loads(s)
    except ValueError:
        return None
    return evt if isinstance(evt, dict) else None


def _assistant_text(message: dict) -> str:
    """AssistantMessage → 纯文本：只取 type=='text' 块，拼接；丢推理/工具块。"""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            t = block.get("text")
            if isinstance(t, str):
                parts.append(t)
    return "".join(parts)


def _final_assistant_text(texts: list[str]) -> str:
    """最终 assistant 文本：取最后一条非空权威 message_end 文本（裁剪两端空白）。"""
    for t in reversed(texts):
        if t.strip():
            return t.strip()
    return ""


ACP_CANCELLED = "需要授权。FA 已取消本次授权请求，这一步未执行。"


def _runtime_issue(runtime: str, detail: str, *, empty: bool = False) -> str:
    """只返回可操作的诊断，避免把模型服务的原始响应、凭据或启动日志交给 Router。"""
    name = RUNTIME_META[runtime]["name"]
    acp_errors = {
        "FA_ACP_LOGIN": "需要登录，请在终端运行 agy login 后重试。",
        "FA_ACP_IMAGE": "未能接收或读取图片，请检查图片文件和模型的图片输入能力。",
        "FA_ACP_SESSION": "无法续接这个原生会话，已保留原任务。",
        "FA_ACP_PERMISSION": ACP_CANCELLED,
        "FA_ACP_FAILURE": "图文会话异常，未收到完整结果。",
    }
    if detail in acp_errors:
        return f"{name} {acp_errors[detail]}"
    text = detail.lower()
    if runtime == "gemini" and "not running in a trusted directory" in text:
        return "Gemini CLI 尚未信任这个工作目录，请先在原生界面核对目录并确认。"
    if re.search(r"opening authentication page|invalid_grant|not logged in|please (?:run /login|log in|sign in)|login required", text):
        return f"{name} 需要登录，请在终端完成登录后重试。"
    if re.search(r"\b401\b|unauthorized|invalid[_ ]api[_ ]key|token is invalid|authentication_failed|invalid bearer token", text):
        status = "（401）" if re.search(r"\b401\b", text) else ""
        return f"{name} 认证失败{status}，请检查该执行器的登录状态或 API 密钥。"
    if re.search(r"\b403\b|forbidden|permission_denied", text):
        return f"{name} 访问被拒绝，请检查账号和模型权限。"
    if re.search(r"\b429\b|rate.limit|too many requests|insufficient_quota", text):
        return f"{name} 请求受限，请检查额度或稍后重试。"
    if re.search(r"model_not_found|model is not supported|unknown model|model not found", text):
        return f"{name} 当前模型不可用，请检查执行器的模型配置和账号权限。"
    if re.search(r"session (?:not found|does not exist)|no conversation found|session_not_found", text):
        return f"{name} 找不到原会话，请检查执行器的账号和工作目录。"
    if re.search(r"timed? ?out|econnreset|econnrefused|connection refused|fetch failed|network error|connection failed", text):
        return f"{name} 无法连接模型服务，请检查网络和代理。"
    if re.search(r"\b50[0234]\b|service unavailable", text):
        return f"{name} 模型服务暂时不可用，请稍后重试。"
    if re.search(r"\bdenied\b", text):
        return f"{name} 拒绝访问（denied），请检查权限。"
    if empty:
        return f"{name} 本轮没有返回正文，请检查执行详情和任务产物。"
    return f"{name} 执行失败，请检查执行器配置和模型服务。"


_IDLE_SECONDS = 240.0


_CODEX_TOOLS = {
    "command_execution": "执行命令",
    "mcp_tool_call": "调用 MCP 工具",
    "file_change": "修改文件",
    "web_search": "搜索网页",
    "collab_tool_call": "协调子任务",
}


def _codex_tool_activity(event_type, item, sizes, progress, on_activity):
    # The activity stream is persisted. Neither commands nor tool arguments,
    # search terms, paths or tool output should be copied into it.
    tool_id = item.get("id")
    if not isinstance(tool_id, str) or not tool_id:
        return
    if tool_id in sizes and sizes[tool_id] is None:
        return  # Terminal IDs stay closed until the next turn, even across replays.
    label = _CODEX_TOOLS[item["type"]]
    if event_type == "item.started":
        if tool_id in sizes:
            return
        sizes[tool_id] = 0
        progress()
        _emit(on_activity, f"\n▶ {label}\n")
    elif event_type == "item.updated" and item["type"] == "command_execution":
        # Only advancing output extends the idle deadline. Never retain its contents.
        output = item.get("aggregated_output")
        if tool_id in sizes and isinstance(output, str) and len(output) > sizes[tool_id]:
            sizes[tool_id] = len(output)
            progress()
    elif event_type == "item.completed":
        sizes[tool_id] = None
        if (item.get("status", "completed") == "completed"
                and not item.get("error") and item.get("exit_code") in (0, None)):
            progress()
            _emit(on_activity, f"\n✓ {label}\n")


class _CommandWatchdog(threading.Thread):
    """One clock per process group. Explicit timeouts are absolute limits."""

    def __init__(self, proc: subprocess.Popen, timeout: Optional[float]):
        super().__init__(daemon=True)
        self.proc = proc
        self.origin = time.monotonic()
        self.deadline = self.origin + (_IDLE_SECONDS if timeout is None else timeout)
        self.ceiling = self.origin + 2 * _IDLE_SECONDS if timeout is None else self.deadline
        self.expired_after: Optional[float] = None
        self._guard = threading.Lock()
        self._done = threading.Event()

    def progress(self) -> None:
        with self._guard:
            now = time.monotonic()
            if now < self.deadline < self.ceiling:
                self.deadline = min(now + _IDLE_SECONDS, self.ceiling)

    def run(self) -> None:
        # Progress only extends the deadline. Wake at the old one and recheck,
        # rather than starting a timer on every token.
        while True:
            with self._guard:
                if self._done.is_set():
                    return
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    self.expired_after = self.deadline - self.origin
                    # A descendant may still own the pipe after the CLI exits.
                    _kill_process_group(self.proc)
                    return
            self._done.wait(remaining)

    def cancel(self) -> None:
        with self._guard:
            self._done.set()
        self.join()


class _CLIOutput:
    """仅接收所选 CLI 的输出协议。忽略推理、工具参数、用户回显和启动日志。"""

    def __init__(self, runtime, native_session, on_session, on_delta, progress):
        self.progress = progress
        self.runtime = runtime
        self.session = native_session
        self.message_id = ""
        self.on_session = on_session
        self.on_delta = on_delta
        self.parts: list[str] = []
        self.actual_model = ""
        self.aider_banner = False
        self.aider_started = False
        self.aider_thinking = False
        self.error = ""
        self.permission_rejected = False
        self.finished = False

    def _bind(self, sid):
        if not isinstance(sid, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", sid):
            return
        if not self.session:
            self.session = sid
            if self.on_session:
                try:
                    self.on_session(sid)
                except Exception:
                    self.error = "无法保存原生会话绑定"
        elif self.session != sid:
            self.error = "执行器返回的会话标识与任务不一致"

    def feed(self, line: str) -> None:
        if self.error:
            return
        if self.runtime == "aider":
            # --no-stream 仍会打印横幅、用量和推理标记。它们不能进入下一轮任务摘要。
            if not self.aider_started and re.fullmatch(r"Aider v\d+\.\d+\.\d+\S*", line.strip()):
                # 模型元数据下载失败的警告可能跨行，位于首个版本横幅之前。
                self.parts.clear()
                self.aider_started = True
                self.aider_banner = True
                return
            if self.aider_banner and line.startswith(("Model: ", "Git repo: ", "Repo-map: ")):
                return
            self.aider_banner = False
            if re.match(r"^(?:Detected dumb terminal,|Tokens: [\d,.k]+ sent,)", line):
                return
            if line.strip() == "► **THINKING**":
                self.aider_thinking = True
                if self.parts and self.parts[-1].strip() == "--------------":
                    self.parts.pop()
                return
            if self.aider_thinking:
                if line.strip() == "► **ANSWER**":
                    self.aider_thinking = False
                return
            # --message 只提供文本，答案本身也可能是 JSON。
            if re.match(r"^(?:litellm\.\w+Error:|Error:|Fatal error:)", line):
                self.error = line.strip()[:200]
                return
            self.parts.append(line)
            return

        event = _parse_event(line)
        if not event:
            if self.runtime == "gemini" and "opening authentication page" in line.lower():
                self.error = "opening authentication page"
            return
        kind = event.get("type")
        if ((kind == "error" and event.get("severity") != "warning")
                or (kind == "result" and event.get("status") == "error")):
            error = event.get("error") or event.get("message")
            if isinstance(error, dict):
                data = error.get("data")
                error = error.get("message") or (data.get("message") if isinstance(data, dict) else "")
            self.error = error if isinstance(error, str) and error else "执行器报告错误"
            return

        text = None
        if self.runtime in ("dsh", "antigravity"):
            if kind == "session":
                self._bind(event.get("sessionId"))
                if self.runtime == "antigravity" and not self.error:
                    self.actual_model = event.get("model") or ""
            elif kind == "text":
                text = event.get("text")
            elif event.get("callId") and ((kind == "tool_call" and event.get("tool"))
                                         or (kind == "tool_result" and event.get("status") == "completed")):
                self.progress()
            elif kind == "final":
                # text 事件可能截断或含中间答复，final 才是完整定稿。
                answer = event.get("text")
                self.parts = [answer] if isinstance(answer, str) else []
                self.finished = True
        elif self.runtime == "gemini":
            if kind == "init":
                self._bind(event.get("session_id"))
            elif kind == "message" and event.get("role") == "assistant":
                text = event.get("content")
            elif kind == "result" and event.get("status") == "success":
                self.finished = True
        elif self.runtime == "opencode":
            part = event.get("part")
            # 2.x auto-rejects prompts and may still emit a successful final answer.
            if kind == "tool_use" and isinstance(part, dict):
                state = part.get("state")
                if isinstance(state, dict) and state.get("status") == "error":
                    message = state.get("error")
                    if isinstance(message, str) and message.startswith((
                        "This non-interactive run cannot ask the user for permission",
                        "Permission denied: external_directory",
                    )):
                        self.permission_rejected = True
                        return
            # Some OpenCode versions report the session only on the message part.
            self._bind(event.get("sessionID"))
            if isinstance(part, dict):
                self._bind(part.get("sessionID"))
            if self.error:
                return
            if isinstance(part, dict) and part.get("sessionID") == self.session and part.get("messageID"):
                self.message_id = part["messageID"]
            if kind == "text" and isinstance(part, dict):
                text = part.get("text")
        if isinstance(text, str) and text and not self.error:
            _emit(self.on_delta, text)
            if self.runtime not in ("dsh", "antigravity"):
                self.parts.append(text)

    def result(self, code: int, stderr: str, cwd: str) -> PiResult:
        output = "".join(self.parts).strip()
        unfinished = self.runtime in ("dsh", "gemini", "antigravity") and not self.finished
        if code or self.error or unfinished or not output:
            reason = _runtime_issue(self.runtime, self.error or stderr, empty=not (code or self.error))
            if self.error in ("执行器返回的会话标识与任务不一致", "无法保存原生会话绑定"):
                reason = self.error
            elif unfinished and not (code or self.error or stderr.strip()):
                reason = f"{self.runtime} 未返回完成事件"
            prefix = f"exit {code}: " if code else ""
            return PiResult(False, prefix + reason, cwd, self.actual_model)
        if self.runtime == "aider":
            _emit(self.on_delta, output)
        actual = model_catalog.opencode_receipt(self.session, self.message_id) if self.runtime == "opencode" else self.actual_model
        return PiResult(True, output, cwd, actual)


def _prepare_images(rt, paths, resources):
    """Keep bytes intact. OpenCode identifies --file image inputs by extension."""
    from local_inbox_source import detect_mime_type
    suffixes = {"image/png": (".png",), "image/jpeg": (".jpg", ".jpeg"),
                "image/webp": (".webp",), "image/gif": (".gif",)}
    prepared = []
    folder = None
    for path in dict.fromkeys(paths):
        if not isinstance(path, str) or not os.path.isabs(path) or not os.path.isfile(path):
            raise ValueError("图片已失效，请重新添加后再试。")
        with open(path, "rb") as fh:
            extensions = suffixes.get(detect_mime_type(fh.read(16)))
            if not extensions:
                raise ValueError("无法读取图片，请使用 PNG、JPEG、WebP 或 GIF。")
            if rt == "opencode" and os.path.splitext(path)[1].lower() not in extensions:
                if not folder:
                    folder = resources.enter_context(tempfile.TemporaryDirectory(prefix="fa-images-"))
                path = os.path.join(folder, f"image-{len(prepared) + 1}{extensions[0]}")
                fh.seek(0)
                with open(path, "xb") as dest:
                    shutil.copyfileobj(fh, dest)
        prepared.append(path)
    return tuple(prepared)


def _image_request(rt, argv, prompt, images, native_session):
    """Prepare a single native message for a client that takes structured stdin."""
    if rt == "claude":
        from acp_worker import image_block
        parts = [dict(type="text", text=prompt)]
        for path in images:
            image = image_block(path)
            parts.append(dict(type="image", source=dict(type="base64",
                              media_type=image["mimeType"], data=image["data"])))
        return argv, dict(type="user", message=dict(role="user", content=parts))
    worker = os.path.join(os.path.dirname(__file__), "acp_worker.py")
    return [os.sys.executable, worker], dict(runtime=rt, cmd=argv, text=prompt,
                                             images=images, session_id=native_session)


class PiAdapter:
    def __init__(self, cli: str = "pi", timeout: Optional[float] = None,
                 stop_grace: float = 5.0) -> None:
        self._cli = cli
        self._timeout = timeout
        self._stop_grace = stop_grace
        # cli 允许指向替身脚本（.py 用当前解释器跑，测试用）
        self._argv0 = cli
        # 运行中进程登记：task_id → Popen（stop 用；dsh 的 stop 走 stop_hook + killpg）
        self._running: dict[str, subprocess.Popen] = {}
        # 原子取消登记：stop 只要执行就记进这里（早于 Popen 注册也算数）。
        # 任务 id 进程内唯一、STOPPED 不可 append 恢复，因此取消登记不清理（同 id 不会再跑）。
        self._canceled: set[str] = set()
        self._closing = False
        self._running_lock = threading.Lock()

    @property
    def uses_local_agents(self) -> bool:
        return self._cli == "pi"

    def _command(self, text: str, session_id: str, cwd: str, model: str = "",
                 runtime: str = "", native_session: str = "", pi_session_file: str = "", images=()) -> list[str]:
        rt = (runtime or "pi").strip().lower()
        if rt not in AGENT_RUNTIMES:
            raise ValueError("没有符合要求的执行器，请选择已安装的 Agent")
        options = []
        if model and self.uses_local_agents:
            arg = runtime_policy.binding(rt, model).get("arg")
            if not arg:
                raise ValueError(f"{RUNTIME_META[rt]['name']} 没有匹配的模型配置，请检查模型档位。本轮未执行。")
            options = ["--model", arg]
        if self._cli.endswith(".py"):
            head = [os.sys.executable, self._cli]
        elif rt != "pi":
            binary = resolve_runtime_bin(rt)
            if not binary:
                raise FileNotFoundError(f"{rt} 不可用，请检查安装和配置，未切换执行器")
            if native_session and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", native_session):
                raise ValueError("执行器会话标识无效，请检查后重试")
            if rt == "antigravity":
                return [binary, "acp", "--stdio"]
            if rt == "dsh":
                if images:
                    return [binary, "--profile", "acp"]
                cmd = [binary, "headless", "--json"]
                if native_session:
                    cmd += ["--session-id", native_session]
                return cmd + ["--", text]
            if rt == "gemini":
                # Gemini 也接受 latest 和数字下标，二者都可能指向别的任务。
                if native_session and (native_session.lower() == "latest" or native_session.isdigit()):
                    raise ValueError("Gemini 续接需要固定会话标识")
                if images:
                    return [binary, "--acp", *options]
                cmd = [binary, "--approval-mode", "default", "--output-format", "stream-json"] + options
                if native_session:
                    cmd += ["--resume", native_session]
                return cmd + ["--prompt=" + text]
            if rt == "opencode":
                cmd = [binary, "run", "--format", "json"] + options
                for image in images:
                    cmd += ["--file", image]
                if native_session:
                    cmd += ["--session", native_session]
                return cmd + ["--", text]
            if rt == "aider":
                if images:
                    raise ValueError("当前 Aider 执行器未接入图片输入。")
                if native_session:
                    raise ValueError("Aider 不支持按原生会话标识续接")
                return [binary, "--no-pretty", "--no-stream", "--no-git", "--no-check-update",
                        "--no-restore-chat-history", *options, "--message=" + text]
            if rt == "claude":
                cmd = [binary, "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "default"] + options
                if native_session:
                    cmd += ["--resume", native_session]
                if images:
                    return cmd + ["--input-format", "stream-json"]
                return cmd + ["--", text]
            if rt != "codex":
                raise ValueError(f"{rt} 尚未配置执行命令，未切换执行器")
            cmd = [binary, "exec", "--sandbox", "workspace-write"]
            if native_session:
                cmd.append("resume")
            cmd += ["--json", "--skip-git-repo-check"] + options
            for img_p in images:
                cmd += ["-i", img_p]
            if native_session:
                cmd.append(native_session)
            return cmd + ["--", text]
        else:
            head = [(resolve_runtime_bin("pi") or self._cli) if self.uses_local_agents else self._cli]
        # `--mode json`：行分隔 JSONL 事件流（见 pi docs json.md），从 message_update
        # 的 assistantMessageEvent.text_delta 即时透出纯文本，message_end 权威定稿；
        # 不传推理/工具 JSON。旧的纯文本替身（不理解该参数）输出仍走原样回退。
        cmd = head + ["-p", "--mode", "json"] + options
        cmd += ["@" + path for path in images]
        if head[0] == _PACKAGED_PI:
            cmd += ["--no-extensions", "--no-skills", "--no-prompt-templates", "--no-themes"]
        if pi_session_file:
            if rt != "pi" or not os.path.isabs(pi_session_file) or not os.path.isfile(pi_session_file):
                raise ValueError("原始 Pi 会话文件不可用")
            return cmd + ["--session", pi_session_file, "--", text]
        cmd += ["--session-id", session_id, "--session-dir", os.path.join(cwd, "sessions"),
                "--", text]
        return cmd

    def clear_cancel(self, task_id: str) -> None:
        """在切换执行 Agent 交接时解除临时取消标记，允许新 Agent 接手同一 task_id。"""
        with self._running_lock:
            self._canceled.discard(task_id)

    def stop(self, task_id: str) -> bool:
        """原子登记取消并终止该任务的运行中进程。

        原子性：先无条件把 task_id 记进 _canceled（与 run 的登记/检查共用 _running_lock），
        即使 stop 早于 Popen 注册到 _running 也算数——之后同一任务的 run 在启动前就被
        拦下，绝不 launch。再按 _running 里有没有该任务的进程决定是否真杀：没有活动进程
        返回 False（取消照记）；有则对整进程组 TERM → bounded 等 → KILL（父退了工具子进程
        残留也照样收），返回 True 表示确实终止了进程。返回语义与 dsh 一致：True = 终止了
        活动进程。
        """
        with self._running_lock:
            self._canceled.add(task_id)          # 原子登记取消（先于一切，早于注册也成立）
            proc = self._running.get(task_id)
        if proc is None:
            return False                          # 没有活动进程可终止（取消照记）
        # 有活动进程可终止的条件：父进程还活着，或父已退但进程组里还有成员（工具子进程残留）。
        # 只看 proc.poll() 会在「父已退、工具子进程残留塞住 stdout 管道」时漏杀 → run 永远阻塞。
        if proc.poll() is None or _process_group_alive(proc):
            _terminate_bounded(proc, self._stop_grace)
            return True
        return False                              # 父已退且进程组干净：没有活动进程可终止

    def shutdown(self) -> None:
        with self._running_lock:
            self._closing = True
            for proc in self._running.values():
                _kill_process_group(proc)

    def run(self, text: str, session_id: str, cwd: Optional[str] = None,
            task_id: Optional[str] = None, on_delta=None,
            model: str = "", tier: str = "", routing_reason: str = "",
            runtime: str = "", native_session: str = "", on_session=None, pi_session_file: str = "",
            expected_binding=None, on_activity=None, session_model: str = "", text_only: bool = False,
            images=(), on_permission=None, on_started=None, on_turn_completed=None) -> PiResult:
        """跑一轮指定执行器。永不抛异常：启动失败/超时/非零退出都转成失败结果。"""
        if cwd is None:
            cwd = task_workspace(task_id or "adhoc")
        cwd = os.path.abspath(cwd)
        rt = (runtime or "pi").strip().lower()
        with ExitStack() as resources:
            try:
                images = _prepare_images(rt, images, resources) if images else ()
                argv = self._command(text, session_id, cwd, model=model, runtime=rt, native_session=native_session,
                                     pi_session_file=pi_session_file, images=images)
            except (OSError, ValueError) as exc:
                return PiResult(False, str(exc), cwd)
            # Keep the same native session and model, but omit tool schemas on
            # self-contained text transformations. This applies to this run only.
            if text_only and not images and self.uses_local_agents:
                if rt == "claude":
                    argv[1:1] = ["--tools", ""]
                elif rt == "pi":
                    argv[1:1] = ["--no-tools"]
            env = os.environ.copy()
            if model:
                env["FA_TASK_MODEL"] = model
            relay = None
            if self.uses_local_agents:
                try:
                    binding = runtime_policy.binding(rt, model) if model else {}
                    if argv[0] == _PACKAGED_PI:
                        if not binding.get("id"):
                            return PiResult(False, "内置 Pi 需要在「运行时」验证模型接口，请先检测 API Key。", cwd)
                        env.update(PI_SKIP_VERSION_CHECK="1", PI_OFFLINE="1")
                    if expected_binding is not None and expected_binding != binding:
                        return PiResult(False, "原供应商映射已更改，请检查运行时设置，未自动切换。", cwd)
                    if model and rt != "dsh" and binding.get("arg") != argv[argv.index("--model") + 1]:
                        return PiResult(False, "模型映射已变更，请重试。", cwd)
                    relay = runtime_policy.configure(rt, model, binding, env, images=bool(images))
                except (OSError, ValueError, RuntimeError, KeyError):
                    return PiResult(False, "执行器已禁用或供应商配置不可用，本轮未启动。", cwd)
            if rt == "opencode" and self.uses_local_agents:
                try:
                    _opencode_headless(env, argv, model)
                except ValueError:
                    return PiResult(False, "无法合并 OpenCode 内联设置，未启动任务。", cwd)
            if tier:
                env["FA_TASK_TIER"] = tier
            if routing_reason:
                env["FA_ROUTING_REASON"] = routing_reason
            if rt:
                env["FA_TASK_RUNTIME"] = rt
            if rt == "aider":
                env["AIDER_SHOW_RELEASE_NOTES"] = "false"
                env["AIDER_YES_ALWAYS"] = "false"
                if self.uses_local_agents:
                    history = runtime_protocols.aider_history(runtime_policy._root(), session_id)
                    try:
                        history.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                        if any(p.is_symlink() for p in (history.parent, history, history.with_name("input"))):
                            raise ValueError()
                    except (ValueError, OSError):
                        return PiResult(False, "无法使用 Aider 独立会话目录", cwd)
                    argv[1:1] = ["--chat-history-file", str(history),
                                 "--input-history-file", str(history.with_name("input"))]
            args = (argv, cwd, env, rt, task_id, session_id, native_session, on_session, on_delta, on_activity)
            # Antigravity runs every turn over the same ACP transport. Never
            # substitute the latest session, put private prompts in argv or pass an API model.
            image_input = dict(images=images, prompt=text) if images or rt == "antigravity" else {}
            if on_permission is not None:
                image_input["on_permission"] = on_permission
            if on_started is not None:
                image_input["on_started"] = on_started
            if rt == "codex" and on_turn_completed is not None:
                image_input["on_turn_completed"] = on_turn_completed
            if relay:
                try:
                    with runtime_protocols.task_endpoint(relay, rt, model, env, argv, runtime_policy._root(),
                                                         session_model=session_model, image_count=len(images)) as endpoint:
                        result = self._run_command(*args, **image_input)
                    if images and not endpoint.images_sent and (result.ok or endpoint.image_rejected):
                        return PiResult(False, "未能把本轮全部图片提交给模型，请检查模型的图片支持和附件大小。", cwd)
                    if endpoint.actual_model and result.actual_model in ("", model):
                        result.actual_model = endpoint.actual_model
                    return result
                except (OSError, ValueError, RuntimeError):
                    return PiResult(False, "无法连接已验证的模型接口。", cwd)
            if rt == "opencode" and self.uses_local_agents:
                try:
                    with cc_switch.opencode_snapshot(env):
                        return self._run_command(*args, **image_input)
                except (OSError, ValueError, RuntimeError):
                    return PiResult(False, "无法使用 OpenCode 的独立配置，请检查本机设置。", cwd)
            return self._run_command(*args, **image_input)

    def _run_command(self, argv, cwd, env, rt, task_id, session_id, native_session, on_session, on_delta, on_activity=None,
                     *, images=(), prompt="", on_permission=None, on_started=None, on_turn_completed=None):
        bridge_input = None
        with ExitStack() as resources:
            # Aider 把 EOF 当成默认同意。预填否定答复，阻止非交互任务确认抓取和安装。
            stdin = subprocess.PIPE if rt == "aider" else subprocess.DEVNULL
            if ((images and rt in ("claude", "dsh", "gemini"))
                    or (rt == "antigravity" and self.uses_local_agents)):
                # Keep base64 out of argv and ps. The child inherits this anonymous file.
                from acp_worker import Failure
                try:
                    argv, body = _image_request(rt, argv, prompt, images, native_session)
                    if self.uses_local_agents and rt != "claude" and callable(on_permission):
                        # Only our own ACP worker speaks this protocol. Keep the
                        # pipe open for one decision at a time, never for raw CLIs.
                        stdin = subprocess.PIPE
                        bridge_input = json.dumps(dict(body, permissions=True)) + "\n"
                    else:
                        stdin = resources.enter_context(tempfile.TemporaryFile())
                        stdin.write((json.dumps(body) + "\n").encode())
                        stdin.seek(0)
                    del body
                except (OSError, Failure):
                    return PiResult(False, "无法准备本轮图片。", cwd)
            # 取消、启动、登记共用锁，避免停止已应答但刚启动的进程还在运行。
            with self._running_lock:
                if self._closing or (task_id is not None and task_id in self._canceled):
                    return PiResult(False, "stopped", cwd)
                try:
                    proc = subprocess.Popen(argv, cwd=cwd, stdin=stdin,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                            env=env, start_new_session=True)
                except (OSError, ValueError) as exc:
                    return PiResult(False, f"could not start: {exc}", cwd)
                if task_id is not None:
                    self._running[task_id] = proc
        if on_started is not None:
            try:
                on_started()
            except Exception:
                # A failed progress notification must never abandon a live child.
                pass
        if rt == "aider" and proc.stdin is not None:
            try:
                proc.stdin.write("n\n" * 128)
                proc.stdin.flush()
            except OSError:
                pass
            # 进程结束前保持管道打开，避免用尽预填答复后收到 EOF 并默认同意。
        raw_out: list[str] = []          # 仅 backward-compatible plain stdout（非 JSON、known 流之前）
        stderr_parts: list[str] = []     # 并发排空的 stderr
        message_deltas: list[str] = []
        assistant_texts: list[str] = []  # message_end 权威 assistant 文本（按序）
        saw_pi_event = False
        codex_finished = False
        codex_tool_sizes: dict[str, Optional[int]] = {}
        watchdog = _CommandWatchdog(proc, self._timeout)

        def publish(chunk: str) -> None:
            if chunk.strip():
                watchdog.progress()
            _emit(on_delta, chunk)

        cli_output = None
        if rt in ("dsh", "gemini", "opencode", "aider", "antigravity") and not self._cli.endswith(".py"):
            cli_output = _CLIOutput(rt, native_session, on_session, publish, watchdog.progress)
        assert proc.stderr is not None
        opencode = proc if rt == "opencode" and self.uses_local_agents else None
        blocked = []
        stderr_thread = threading.Thread(target=_drain, args=(proc.stderr, stderr_parts, opencode, blocked), daemon=True)
        stderr_thread.start()
        watchdog.start()

        def active():
            with self._running_lock:
                return (not self._closing and task_id not in self._canceled
                        and watchdog.expired_after is None)

        def is_alive():
            return active() and proc.poll() is None

        binding_error = ""
        stream_error = ""
        actual_model = ""
        runtime_error: Optional[OSError] = None
        try:
            assert proc.stdout is not None
            if bridge_input:
                proc.stdin.write(bridge_input)
                proc.stdin.flush()
            for line in proc.stdout:                 # 与 stderr 线程并发排空 stdout
                if binding_error:
                    continue
                if cli_output:
                    if bridge_input:
                        event = _parse_event(line) or {}
                        if event.get("type") == "fa_permission":
                            approved = False
                            if cli_output.session and not cli_output.error and is_alive():
                                watchdog.progress()
                                try:
                                    info = dict(tool=event["tool"], detail=event["detail"])
                                    approved = on_permission(info, is_alive) is True
                                except Exception:
                                    pass  # Failure or UI teardown is never consent.
                            if is_alive():
                                proc.stdin.write("1\n" if approved else "0\n")
                                proc.stdin.flush()
                            continue
                    cli_output.feed(line)
                    if cli_output.permission_rejected:
                        blocked.append("permission")
                        _terminate_bounded(proc, grace=1)
                        break
                    continue
                evt = _parse_event(line)
                if evt is not None:
                    # structured = 解析出的 JSON object + string type；绝不 raw 透出 JSON metadata/推理。
                    etype = evt.get("type")
                    if rt in ("codex", "claude", "pi"):
                        sid = None
                        if rt == "pi" and etype == "session" and evt.get("id") and not self._cli.endswith(".py"):
                            if evt["id"] != (native_session or session_id):
                                binding_error = "Pi 返回的会话标识与任务不一致"
                                continue
                        if rt == "codex" and etype == "thread.started":
                            sid = evt.get("thread_id")
                        elif rt == "claude" and (etype == "result" or (etype == "system" and evt.get("subtype") == "init")):
                            sid = evt.get("session_id")
                        if sid is not None:
                            if not isinstance(sid, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", sid):
                                binding_error = "执行器返回的会话标识无效"
                                continue
                            if native_session and native_session != sid:
                                binding_error = "执行器返回的会话标识与任务不一致"
                            elif not native_session and on_session:
                                try:
                                    on_session(sid)
                                except Exception:
                                    binding_error = "无法保存原生会话绑定"
                            native_session = sid
                            if binding_error:
                                continue
                    # CLI 可能在失败时仍以 0 退出，或在断线重试后成功。
                    if rt == "codex":
                        if etype in ("thread.started", "turn.started"):
                            assistant_texts.clear()
                            codex_tool_sizes.clear()
                            codex_finished = False
                        if etype in ("error", "turn.failed") or (etype == "turn.completed" and evt.get("error")):
                            saw_pi_event = True
                            if etype != "error":
                                codex_finished = True
                            assistant_texts.clear()
                            stream_error = _runtime_issue(rt, str(evt.get("error") or evt.get("message") or ""))
                            continue
                        if codex_finished:
                            continue  # No more output until a new turn. Failures above still win.
                        if etype == "turn.completed":
                            codex_finished = True
                            saw_pi_event = True
                            if not assistant_texts:
                                continue
                            stream_error = ""
                            # A completed turn can precede CLI exit. This is a
                            # timing signal only; cancellation and exit code still win.
                            if on_turn_completed is not None and active():
                                try:
                                    on_turn_completed()
                                except Exception:
                                    pass
                    if rt == "claude" and etype in ("assistant", "result"):
                        if evt.get("is_error") or evt.get("error"):
                            saw_pi_event = True
                            stream_error = _runtime_issue(rt, str(evt))
                            continue
                        if etype == "result" and evt.get("subtype") == "success":
                            stream_error = ""
                    if isinstance(etype, str) and etype in _PI_EVENT_TYPES:
                        saw_pi_event = True          # known JSON stream 开始
                        if etype == "message_update":
                            ame = evt.get("assistantMessageEvent")
                            if isinstance(ame, dict) and ame.get("type") == "text_delta":
                                delta = ame.get("delta")
                                if isinstance(delta, str) and delta:
                                    message_deltas.append(delta)
                                    publish(delta)  # 纯文本 delta 即时透出，不等整行/退出
                        elif etype == "message_end":
                            msg = evt.get("message")
                            if isinstance(msg, dict) and msg.get("role") == "assistant":
                                if msg.get("stopReason") in ("error", "aborted") or msg.get("errorMessage"):
                                    stream_error = _runtime_issue(rt, str(msg.get("errorMessage") or ""))
                                    assistant_texts.clear()
                                else:
                                    stream_error = ""
                                    if rt == "pi" and model_catalog.valid_id(msg.get("model")):
                                        actual_model = msg["model"]
                                    complete_text = _assistant_text(msg)
                                    assistant_texts.append(complete_text)
                                    # Some Pi transports only publish message_end, even before tools.
                                    streamed = "".join(message_deltas)
                                    if complete_text and complete_text != streamed:
                                        suffix = complete_text.removeprefix(streamed)
                                        publish(suffix if complete_text.startswith(streamed)
                                              else "\n" + complete_text)
                                message_deltas.clear()
                        elif etype == "tool_execution_start" and evt.get("toolName"):
                            watchdog.progress()
                            _emit(on_activity, f"\n▶ {evt['toolName']}\n")
                        elif evt.get("toolCallId") and (
                                (etype == "tool_execution_update" and evt.get("partialResult"))
                                or (etype == "tool_execution_end" and not evt.get("isError"))):
                            watchdog.progress()
                    elif isinstance(etype, str) and etype in ("thread.started", "turn.started", "turn.completed", "item.started", "item.updated", "item.completed"):
                        # Codex CLI --json streaming events
                        saw_pi_event = True
                        item = evt.get("item") if isinstance(evt.get("item"), dict) else {}
                        itype = item.get("type")
                        if rt == "codex" and isinstance(itype, str) and itype in _CODEX_TOOLS:
                            _codex_tool_activity(etype, item, codex_tool_sizes, watchdog.progress, on_activity)
                        elif etype == "item.completed" and itype in ("agent_message", "message"):
                            t = item.get("text")
                            if (not isinstance(t, str) or not t.strip() or item.get("role", "assistant") != "assistant"
                                    or item.get("status", "completed") != "completed"):
                                continue
                            if item.get("phase") == "commentary":
                                watchdog.progress()
                                _emit(on_activity, t + "\n")
                            elif item.get("phase") in (None, "final_answer"):
                                # Earlier CLIs did not emit phases or turn.completed.
                                assistant_texts.append(t)
                                publish(t + "\n")
                    elif isinstance(etype, str) and etype in ("system", "assistant", "user", "result"):
                        # Claude Code --output-format stream-json events
                        saw_pi_event = True
                        if etype == "assistant":
                            msg = evt.get("message") if isinstance(evt.get("message"), dict) else {}
                            if rt == "claude" and model_catalog.valid_id(msg.get("model")):
                                actual_model = msg["model"]
                            for blk in (msg.get("content") or []):
                                if not isinstance(blk, dict):
                                    continue
                                if blk.get("type") == "tool_use" and blk.get("name"):
                                    publish(f"\n▶ {blk['name']}\n")
                                elif blk.get("type") == "text" and blk.get("text"):
                                    assistant_texts.append(str(blk["text"]))
                                    publish(str(blk["text"]))
                        elif etype == "result" and isinstance(evt.get("result"), str) and evt["result"].strip():
                            assistant_texts.append(evt["result"].strip())
                    # unknown structured events 忽略；raw JSON 不落 raw_out、不透 on_delta
                    continue
                if saw_pi_event or (rt == "codex" and not self._cli.endswith(".py")):
                    continue                     # known JSON stream 开始后 raw line 忽略
                raw_out.append(line)             # 仅 backward-compatible plain stdout
                _emit(on_delta, line)               # legacy 纯文本行原样流式
            proc.wait()
        except OSError as exc:
            _kill_process_group(proc)
            runtime_error = exc
        finally:
            stderr_thread.join(timeout=5)
            if proc.stdin is not None and (rt == "aider" or bridge_input):
                _close(proc.stdin)
            _close(proc.stdout)
            _close(proc.stderr)
            watchdog.cancel()
            with self._running_lock:
                canceled = self._closing or task_id in self._canceled
                if task_id is not None and self._running.get(task_id) is proc:
                    self._running.pop(task_id, None)
        if rt == "codex" and canceled:
            # A CLI may acknowledge SIGTERM and still exit zero during teardown.
            return PiResult(False, "stopped", cwd)
        err = "".join(stderr_parts)
        out_raw = "".join(raw_out)
        if blocked:
            reason = "需要权限确认，FA 未授权该操作" if blocked[0] == "permission" else "需要你回答原生会话中的问题"
            return PiResult(False, f"OpenCode {reason}。本轮已停止，请在 OpenCode 中确认后继续。", cwd)
        if watchdog.expired_after is not None:
            return PiResult(False, f"timeout after {watchdog.expired_after:.0f}s", cwd)
        if runtime_error is not None:
            return PiResult(False, f"runtime error: {runtime_error}", cwd)
        if binding_error:
            return PiResult(False, binding_error, cwd)
        if cli_output:
            return cli_output.result(proc.returncode, err, cwd)
        if stream_error:
            return PiResult(False, stream_error, cwd)
        if proc.returncode != 0:
            if saw_pi_event or not self._cli.endswith(".py"):
                return PiResult(False, f"exit {proc.returncode}: {_runtime_issue(rt, err or out_raw)}", cwd)
            reason = (err or out_raw or "").strip()  # legacy 纯文本保留原始清晰失败
            return PiResult(False, f"exit {proc.returncode}: {reason[:200]}", cwd)
        if saw_pi_event:
            out = _final_assistant_text(assistant_texts)   # 权威 message_end，不用累计 delta
        else:
            out = out_raw.strip()                          # legacy 纯文本
        if not out:
            return PiResult(False, _runtime_issue(rt, err, empty=True), cwd)
        return PiResult(True, out, cwd, actual_model)
