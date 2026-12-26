"""Open a persisted session in its owning runtime. No task dispatch or prompt."""
import json
import os
import sys
from pathlib import Path
import re
import selectors
import shlex
import subprocess
import tempfile
import threading
import time

import adapters
import agent_sessions
import cc_switch
import model_catalog
import runtime_policy
import runtime_protocols


def _resolve(engine, store, data):
    task = engine.worker_snapshot(data["task_id"])
    fa_id = data["session_id"]
    if data.get("source_agent"):
        sources = task.round_reports.get(task.round, {}).get("sources", [])
        item = next((r for r in sources if r.get("session_id") == fa_id
                     and r.get("agent") == data["source_agent"]), None)
        if not item:
            raise ValueError("该来源不属于当前任务")
        if item["url"].startswith("/task-session/"):
            tid = item["url"].split("/")[-1]
            owner = next((r for r in engine.session_index(ticket_id=tid)
                          if r["native_id"] == fa_id), None)
            if not owner:
                raise ValueError("原任务已交接，请从原任务打开对应轮次")
            return _resolve(engine, store, dict(task_id=tid, session_id=owner["session_id"]))
        return agent_sessions.native_source(fa_id, item["agent"]), None
    if fa_id == task.session_id:
        rt, model = task.runtime, task.model
        session_model = task.session_model or model
        pid = (task.dispatch.get("binding") or {}).get("id")
        external = task.external
    else:
        prev = next((h for h in task.runtime_history if h["from_session_id"] == fa_id), None)
        if not prev:
            raise ValueError("此会话不属于该任务")
        rt, model, pid = prev["from_runtime"], prev["from_model"], prev.get("from_profile")
        session_model = prev.get("from_session_model") or model
        external = prev.get("from_external")
    if external:
        return agent_sessions.native_source(external["native_id"], rt), None
    sid = fa_id if rt == "pi" else store.get_runtime_session(fa_id, rt)
    if not sid:
        raise ValueError("此轮尚未绑定原生会话")
    root = None
    if pid and rt in ("dsh", "codex", "claude", "gemini", "opencode", "aider"):
        if not re.fullmatch(r"(?:localproxy-dsh|fa)-[a-f0-9]{16}", pid):
            raise ValueError("无法确认原执行器配置目录")
        if not model_catalog.valid_id(model) or not model_catalog.valid_id(session_model):
            raise ValueError("无法确认原会话的模型")
        if rt not in ("opencode", "aider"):
            root = runtime_protocols.session_root(runtime_policy._root(), rt, pid, session_model)
        if root and not root.is_dir():
            raise ValueError("原执行器的会话目录已不存在")
    workspace = task.workspace or str(Path(adapters.out_base()) / task.id)
    return dict(runtime=rt, native_id=sid, workspace=workspace, profile=pid, model=model), root


def _terminal(argv, cwd, env):
    # Terminal opens a one-use file. No Apple Events permission, user prompt,
    # provider key or command supplied by the browser.
    # Do not let opening a transcript trigger a global package upgrade.
    env = dict(env, npm_config_dry_run="true", DISABLE_AUTOUPDATER="1",
               OPENCODE_DISABLE_AUTOUPDATE="true")
    script = tempfile.NamedTemporaryFile(prefix="fa-session-", suffix=".command", delete=False, mode="w")
    path = Path(script.name)
    try:
        with script:
            script.write('#!/bin/sh\nset -e\n/bin/rm -f "$0"\n')
            script.write("cd " + shlex.quote(str(cwd)) + "\n")
            script.write("exec " + shlex.join(["/usr/bin/env", *[k+"="+str(v) for k,v in env.items()], *argv]) + "\n")
        path.chmod(0o700)
        subprocess.run(["/usr/bin/open", "-a", "Terminal", str(path)], check=True, timeout=8)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


_web = {}
_lock = threading.Lock()


def _stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    proc.stdout.close()


def shutdown():
    with _lock:
        for proc, _ in _web.values():
            _stop(proc)
        _web.clear()


def _dsh_web(binary, root, sid):
    # DSH Desktop's dsh://open only focuses the app. Its own Web profile
    # can restore a specific session, including those in private FA homes.
    sessions = root / "sessions"
    matches = [p for p in sessions.glob("*/" + sid) if p.is_dir() and not p.is_symlink()
               and p.resolve().is_relative_to(sessions.resolve()) and any(p.glob("session.*jsonl*"))]
    if len(matches) != 1:
        raise ValueError("找不到唯一的 DSH 会话文件，请查看 FA 记录")
    with _lock:
        if root in _web:
            proc, url = _web[root]
            if proc.poll() is None:
                return url
            _stop(proc)
            del _web[root]
        env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "TMPDIR") if k in os.environ}
        proc = subprocess.Popen([binary, "web", "--no-open", "--host", "127.0.0.1", "--port", "0"],
                                cwd=Path.home(), env=dict(env, DSH_HOME=str(root)),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                start_new_session=True)
        try:
            buf = b""
            deadline = time.monotonic() + 18
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while time.monotonic() < deadline and selector.select(max(0, deadline-time.monotonic())):
                    chunk = os.read(proc.stdout.fileno(), 8192)
                    if not chunk:
                        break
                    buf = (buf + chunk)[-32768:]
                    match = re.search(rb"http://127\.0\.0\.1:[0-9]+/\?token=[a-zA-Z0-9._~%=-]+(?=\s)", buf)
                    if match:
                        url = match[0].decode()
                        _web[root] = (proc, url)
                        threading.Thread(target=_drain, args=(proc.stdout,), daemon=True).start()
                        return url
            raise ValueError("DSH Web 未能启动，请检查 DSH 版本或查看 FA 记录")
        except BaseException:
            _stop(proc)
            raise


def _drain(pipe):
    try:
        while pipe.read(8192):
            pass
    except (OSError, ValueError):
        pass


def open_native(engine, store, data):
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) and data[k]
                                             for k in ("task_id", "session_id")):
        raise ValueError("缺少任务或会话标识")
    source, root = _resolve(engine, store, data)
    rt, sid = source["runtime"], source["native_id"]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", sid) or sid.lower() == "latest" or sid.isdigit():
        raise ValueError("原生会话标识无效")
    if rt not in adapters.AGENT_RUNTIMES:
        raise ValueError("该执行器暂不支持打开指定会话")
    full_uuid = re.fullmatch(r"(?i)[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", sid)
    if rt == "antigravity" and not full_uuid:
        # agy also accepts prefixes, which cannot identify a durable FA binding.
        raise ValueError("缺少完整的 Antigravity 原生会话 ID")
    if rt == "codex" and not root and full_uuid:
        if Path("/Applications/ChatGPT.app").is_dir() or Path("/Applications/Codex.app").is_dir():
            try:
                subprocess.run(["/usr/bin/open", "-b", "com.openai.codex", "codex://threads/" + sid],
                               check=True, timeout=8)
                return dict(runtime=rt)
            except (OSError, subprocess.CalledProcessError):
                pass  # A stale app registration should not prevent CLI resume.
    binary = adapters.resolve_runtime_bin(rt)
    if not binary or not Path(binary).is_absolute():
        raise ValueError("未找到本机执行器，请检查安装状态")
    if rt == "dsh":
        url = _dsh_web(binary, root or Path.home() / ".dsh", sid)
        return dict(runtime=rt, url=url, session=sid)
    cwd = Path(source["workspace"])
    if not cwd.is_absolute() or not cwd.is_dir():
        raise ValueError("原工作目录不可用，请查看 FA 记录")
    if rt == "pi":
        sid = source.get("file") or agent_sessions.pi_task_file(cwd, sid)
    if rt == "aider":
        history = runtime_protocols.aider_history(runtime_policy._root(), sid)
        if (history.parent.is_symlink() or history.is_symlink() or not history.is_file()
                or not history.stat().st_size):
            raise ValueError("找不到这次任务的 Aider 独立历史")
        model = source.get("model")
        argv = [sys.executable, "-I", "-B", str(Path(__file__).with_name("aider_view.py")),
                binary, str(history), model if model_catalog.valid_id(model) else ""]
    else:
        flag = {"pi": "--session", "codex": "resume", "claude": "--resume",
                "gemini": "--resume", "opencode": "--session", "antigravity": "--resume"}[rt]
        argv = [binary, flag, sid]
    env = {}
    if root or (rt == "opencode" and source.get("profile")):
        _viewer_config(rt, source, root, argv, env)
    _terminal(argv, cwd, env)
    return dict(runtime=rt)


def _viewer_config(rt, source, root, argv, env):
    # FA's per-turn relay has already stopped. Reproduce the provider identity
    # for local history without exporting credentials or calling a live provider.
    url = "http://127.0.0.1:0"
    model = source["model"]
    if rt == "opencode":
        provider = cc_switch.provider_config(rt, dict(name="FA", url=url + "/v1", models=[model]))
        provider["options"]["apiKey"] = "history-only"
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps({"provider": {source["profile"]: provider}})
    else:
        runtime_protocols.setup(rt, root, url, "history-only", model, env, argv)
        if rt == "claude":
            env["ANTHROPIC_AUTH_TOKEN"] = env.pop("ANTHROPIC_API_KEY")
        argv.extend(["--model", model])
