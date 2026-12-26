"""One ACP turn for FA's non-interactive DSH, Gemini and Antigravity workers.

Like cc-connect's agent/acp/session.go, negotiate resume vs load and ignore
history replay. Send images as ACP content blocks, not untrusted path text.
The outer adapter owns timeouts and cancellation of the whole process group.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys

from local_inbox_source import detect_mime_type
from model_catalog import valid_id


class Failure(Exception):
    """Only fixed codes cross the process boundary. ACP errors can echo the request."""


_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


_AGY_ID = re.compile(r"(?i)[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")


def rpc_error(method, error, runtime=""):
    if runtime == "antigravity" and (
        (isinstance(error, dict) and error.get("code") == -32000)
        or re.search(r"auth(?:entication)? required|not logged in|please (?:log|sign) in", str(error), re.I)
    ):
        return "FA_ACP_LOGIN"
    if method in ("session/resume", "session/load"):
        return "FA_ACP_SESSION"
    detail = str(error).lower()
    status = re.search(r"\b(401|403|429|50[0234])\b", detail)
    if status:
        return status[1]
    if method == "session/prompt" and "image" in detail:
        return "FA_ACP_IMAGE"
    return "FA_ACP_FAILURE"


def emit(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)), flush=True)


def image_block(path):
    path = Path(path)
    if not path.is_absolute() or not path.is_file():
        raise Failure("FA_ACP_IMAGE")
    try:
        data = path.read_bytes()
    except OSError:
        raise Failure("FA_ACP_IMAGE") from None
    mime = detect_mime_type(data)
    if mime not in ("image/png", "image/jpeg", "image/webp", "image/gif"):
        raise Failure("FA_ACP_IMAGE")
    return dict(type="image", mimeType=mime, data=base64.b64encode(data).decode("ascii"))


# ACP titles and explanations are agent-generated, and can be abbreviated. Only
# render recognized action parameters. Never substitute a redacted preview.
_UNSAFE = re.compile(
    r"(?i)authorization|cookie|bearer\s|password|passwd|api[-_ ]?key|token|secret|credential|private[-_ ]?key"
    r"|密码|密钥|令牌|口令|github_pat_|\bbasic\s+[a-z0-9+._~/-]{8,}|eyJ[\w-]+\.[\w-]+\.[\w-]+"
    r"|\.env\b|\.ssh\b|id_rsa|data:|base64|://[^/\s]+@|\b(?:sk-|gh[pousr]_|AIza|AKIA|xox[baprs]-)"
    r"|iVBORw0KGgo|R0lGOD|/9j/|[a-z0-9+=_-]{64,}|…|\.\.\.|\[(?:redacted|hidden|truncated)\]|\*{3,}|\{\s*\""
)


def _displayable(text):
    return (isinstance(text, str) and 0 < len(text) <= 4096 and text.strip()
            and text.replace("\n", " ").isprintable() and not _UNSAFE.search(text))


def permission_info(call):
    """Build an in-memory description from one pending ACP call, or fail closed."""
    kind, title = call.get("kind"), call.get("title")
    raw = call.get("rawInput", call.get("args", {}))
    if (not isinstance(raw, dict) or call.get("args", raw) != raw
            or call.get("status") not in (None, "pending", "in_progress")
            or call.get("hidden") or call.get("truncated") or call.get("_meta")):
        return None
    args = {k: v for k, v in raw.items() if v is not None}
    if kind == "other" and title in ("bash", "pwsh"):
        kind = "execute"
    if kind == "execute":
        if call.get("name") not in (None, "run_command", "run_shell_command", "execute", "bash", "pwsh"):
            return None
        commands = [args.pop(k) for k in ("command", "CommandLine", "commandLine", "command_line") if k in args]
        folders = [args.pop(k) for k in ("cwd", "Cwd", "workdir", "workingDirectory", "working_directory") if k in args]
        if len(commands) != 1 or len(folders) > 1 or not _displayable(commands[0]):
            return None
        folder = folders[0] if folders else os.getcwd()
        if not _displayable(folder) or "\n" in folder:
            return None
        fields = [f"工作目录  {os.path.join(os.getcwd(), folder)}"]
        for key, value in args.items():
            if key in ("description", "toolSummary", "justification") and isinstance(value, str):
                continue  # untrusted prose, not part of the command
            if (key in ("timeout", "timeoutMs", "WaitMsBeforeAsync") and type(value) in (int, float)
                    or key in ("SafeToAutoRun", "run_in_background") and type(value) is bool
                    or key == "sandbox_permissions" and isinstance(value, str) and re.fullmatch(r"[a-z_]+", value)):
                label = {"WaitMsBeforeAsync": "转入后台前等待（毫秒）", "timeoutMs": "超时（毫秒）",
                         "timeout": "超时", "run_in_background": "后台执行", "sandbox_permissions": "沙箱权限",
                         "SafeToAutoRun": "Agent 标记为可自动执行"}.get(key, key)
                fields.append(f"{label}  {value}")
            else:
                return None
        detail = "\n".join([*fields, "命令", commands[0]])
        tool = "执行命令"
    elif kind in ("read", "edit", "delete"):
        paths = [args.pop(k) for k in ("path", "file_path", "filePath", "AbsolutePath", "TargetFile") if k in args]
        locations, content = call.get("locations") or [], call.get("content") or []
        if not isinstance(locations, list) or not isinstance(content, list):
            return None
        if not all(isinstance(block, dict) for block in locations + content):
            return None
        paths += [loc.get("path") for loc in locations]
        paths += [block.get("path") for block in content if block.get("type") == "diff"]
        if not paths or not all(_displayable(p) and "\n" not in p for p in paths):
            return None
        targets = {os.path.join(os.getcwd(), p) for p in paths}
        if len(targets) != 1 or set(args) - {"description", "toolSummary", "content", "CodeContent"}:
            return None
        detail = targets.pop()
        tool = {"read": "读取文件", "edit": "修改文件", "delete": "删除文件"}[kind]
    else:
        return None
    return dict(tool=tool, detail=detail) if _displayable(detail) else None


def once_option(options):
    if not isinstance(options, list):
        return None
    seen, once = set(), []
    for option in options:
        if not isinstance(option, dict):
            return None
        key, kind = option.get("optionId"), option.get("kind")
        if (not isinstance(key, str) or not key.strip() or key in seen
                or kind not in ("allow_once", "allow_always", "reject_once", "reject_always")):
            return None
        seen.add(key)
        if kind == "allow_once":
            if "always" in key.lower():
                return None
            once.append(key)
    return once[0] if len(once) == 1 else None


class Turn:
    def __init__(self, runtime, proc):
        self.runtime = runtime
        self.proc = proc
        self.sequence = 0
        self.session = ""
        self.answer = []
        self.image_tools = set()
        self.permissions = False
        self.tools = {}
        self.asked = set()
        self.closed_tools = set()

    def confirm(self, info):
        emit("fa_permission", **info)
        # A dead ACP peer must also dismiss the outer app's pending prompt.
        while self.proc.poll() is None:
            if select.select([sys.stdin], [], [], 0.2)[0]:
                return sys.stdin.buffer.readline(3) == b"1\n" and self.proc.poll() is None
        return False

    def permission(self, frame):
        params = frame.get("params")
        if not self.permissions or not self.session or not isinstance(params, dict):
            return None
        call = params.get("toolCall")
        if params.get("sessionId") != self.session or not isinstance(call, dict):
            return None
        key = call.get("toolCallId")
        option = once_option(params.get("options"))
        if (not isinstance(key, str) or not key.strip() or not option or key in self.closed_tools
                or type(frame.get("id")) not in (str, int) or frame["id"] in self.asked):
            return None
        self.asked.add(frame["id"])
        self.closed_tools.add(key)
        prior = self.tools.pop(key, {})
        if any(k in prior and k in call and prior[k] != call[k]
               for k in ("kind", "name", "rawInput", "args", "locations", "hidden", "truncated")):
            return None
        info = permission_info({**prior, **call})
        if info and self.confirm(info):
            return option
        return None

    def send(self, **message):
        self.proc.stdin.write((json.dumps(dict(jsonrpc="2.0", **message)) + "\n").encode())
        self.proc.stdin.flush()

    def update(self, params):
        if params.get("sessionId") != self.session:
            return
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            if content.get("type") != "text" or not isinstance(content.get("text"), str):
                return
            text = content["text"]
            self.answer.append(text)
            if self.runtime in ("dsh", "antigravity"):
                emit("text", text=text)
            else:
                emit("message", role="assistant", content=text)
        elif kind in ("tool_call", "tool_call_update"):
            # Do not expose raw arguments, file contents, terminal output or reasoning.
            call_id = update.get("toolCallId")
            if self.permissions and isinstance(call_id, str):
                if update.get("status") in ("completed", "failed"):
                    self.closed_tools.add(call_id)
                    self.tools.pop(call_id, None)
                elif call_id not in self.closed_tools:
                    # DSH sends arguments on tool_call, followed by a permission
                    # request containing just its ID. Do not retain tool output.
                    fields = ("kind", "title", "name", "args", "rawInput", "locations",
                              "status", "hidden", "truncated", "_meta")
                    self.tools.setdefault(call_id, {}).update((k, update[k]) for k in fields if k in update)
            if kind == "tool_call":
                self.answer.clear()
                if update.get("title") == "read_image":
                    self.image_tools.add(call_id)
            emit("tool_call" if kind == "tool_call" else "tool_result",
                 callId=call_id, tool=update.get("kind") or "other", status=update.get("status"))
            if update.get("status") == "failed" and call_id in self.image_tools:
                raise Failure("FA_ACP_IMAGE")

    def call(self, method, **params):
        self.sequence += 1
        self.send(id=self.sequence, method=method, params=params)
        for line in self.proc.stdout:
            response = json.loads(line)
            if "method" in response:
                if "id" in response:
                    if response["method"] == "session/request_permission":
                        option = self.permission(response) if method == "session/prompt" else None
                        if option:
                            self.send(id=response["id"], result={"outcome": {"outcome": "selected", "optionId": option}})
                            continue
                        self.send(id=response["id"], result={"outcome": {"outcome": "cancelled"}})
                        raise Failure("FA_ACP_PERMISSION")
                    self.send(id=response["id"], error=dict(code=-32601, message="Method not found"))
                elif method == "session/prompt" and response["method"] == "session/update":
                    self.update(response["params"])
                continue
            if response.get("id") != self.sequence:
                continue
            if "error" in response:
                raise Failure(rpc_error(method, response["error"], self.runtime))
            return response["result"]
        raise Failure("FA_ACP_FAILURE")

    def run(self, request):
        caps = self.call("initialize", protocolVersion=1, clientCapabilities={})["agentCapabilities"]
        images = request["images"]
        if images and (caps.get("promptCapabilities") or {}).get("image") is not True:
            raise Failure("FA_ACP_IMAGE")
        # Image first also avoids treating a leading slash in user text as a Gemini command.
        blocks = [image_block(path) for path in images]
        if request["text"]:
            blocks.append(dict(type="text", text=request["text"]))
        options = dict(cwd=os.getcwd(), mcpServers=[])
        sid = request.get("session_id") or ""
        session_pattern = _AGY_ID if self.runtime == "antigravity" else _SESSION_ID
        if sid:
            if not session_pattern.fullmatch(sid):
                raise Failure("FA_ACP_SESSION")
            if isinstance((caps.get("sessionCapabilities") or {}).get("resume"), dict):
                method = "session/resume"
            elif caps.get("loadSession") is True:
                method = "session/load"
            else:
                raise Failure("FA_ACP_SESSION")
            result = self.call(method, sessionId=sid, **options)
            if result.get("sessionId", sid) != sid:
                raise Failure("FA_ACP_SESSION")
        else:
            result = self.call("session/new", **options)
            sid = result.get("sessionId")
            if not isinstance(sid, str) or not session_pattern.fullmatch(sid):
                raise Failure("FA_ACP_SESSION")
        self.session = sid
        self.permissions = request.get("permissions") is True
        if self.runtime == "antigravity":
            # Native mode reports its own model. Never substitute FA's router model.
            model = (result.get("models") or {}).get("currentModelId")
            emit("session", sessionId=sid, model=model if valid_id(model) else "")
        elif self.runtime == "dsh":
            emit("session", sessionId=sid)
        else:
            emit("init", session_id=sid)
        result = self.call("session/prompt", sessionId=sid, prompt=blocks)
        answer = "".join(self.answer)
        if result.get("stopReason") != "end_turn" or not answer.strip():
            raise Failure("FA_ACP_FAILURE")
        if self.runtime in ("dsh", "antigravity"):
            emit("final", text=answer)
        else:
            emit("result", status="success")


def main():
    try:
        request = json.loads(sys.stdin.buffer.readline())
        if request["runtime"] not in ("dsh", "gemini", "antigravity"):
            raise Failure("FA_ACP_FAILURE")
        # No shell, no new process group. Never relay the CLI's raw diagnostics.
        with subprocess.Popen(request["cmd"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as proc:
            try:
                Turn(request["runtime"], proc).run(request)
            finally:
                try:
                    proc.stdin.close()
                except BrokenPipeError:
                    pass
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        proc.kill()
        return 0
    except Exception as exc:
        emit("error", error=str(exc) if isinstance(exc, Failure) else "FA_ACP_FAILURE")
        return 1


if __name__ == "__main__":
    sys.exit(main())
