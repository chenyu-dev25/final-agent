"""Find recorded Git branches in local agent history."""
from __future__ import annotations

import json
import math
import os
import re
import shlex
from itertools import zip_longest
from time import monotonic
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path

import agent_sessions


_HISTORY = re.compile(
    r"今天|今日|昨天|昨日|前天|今早|昨晚|上午|下午|午后|中午|晚上|刚才|方才|之前|此前|先前|昨[天早晚]"
    r"|上次|那次|当时|那会儿|那个|那件|刚(?:刚)?(?:跑|做|处理|查|改|修|开|用)"
    r"|(?:跑|做|处理|查|改|修|开|用)过|\b(?:earlier|yesterday|today|last time|this afternoon|that task)\b",
    re.I,
)
_QUESTION = re.compile(
    r"哪[个里儿条边]|什么|啥|是[哪什]|叫[什啥]|在哪|查(?:找|下|一下)?|找(?:找|到|一下)?|看看|确认|[？?]"
    r"|\b(?:where|which|what|find|locate|look up)\b",
    re.I,
)
_MUTATION = re.compile(
    r"(?:创建|新建|切换|合并|删除|检出|推送|重命名)\s*(?:个|到|这个|那个|刚才的|昨天的|一个|新的|该)?\s*(?:Git\s*)?分支"
    r"|把.{0,80}分支.{0,15}(?:删掉|删除|合并|推送|切换|重命名)"
    r"|(?:并且?|然后|再|帮我)\s*(?:切换|改名|删除|合并|检出|推送)(?:到|回|去|过去|一下)?"
    r"|^\s*(?:请\s*|帮我\s*)*(?:创建|新建|切换|合并|删除|检出|推送|重命名)"
    r"|\b(?:git\s+(?:switch|checkout|merge|push)|(?:create|switch|delete|merge|push|rename)\s+(?:to\s+)?(?:the\s+|a\s+)?branch)\b",
    re.I,
)
_GENERAL = re.compile(r"怎么|如何|为什么|是什么意思|有什么区别|\bhow (?:do|can|to|does)\b", re.I)
_BRANCH_QUESTION = re.compile(r"分支|\bbranch\b", re.I)
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_REF_CHARS = r"[\w./@+\-]"
_REF_WORD = rf"{_REF_CHARS}+"
_REPORTED_BRANCH = re.compile(
    rf"(?:当前分支(?:名)?(?:是|为|[:：])\s*|(?:所在|使用的|本次的|工作)分支(?:是|为|[:：])\s*"
    rf"|(?:已切换到|已在|已创建)\s*[`'\"“]?(?={_REF_WORD}[`'\"”]?\s*(?:分支|上))"
    rf"|(?:^|[\n。])\s*(?:[-*]\s*)?(?:分支|(?:current |git )?branch)\s*[:：]\s*"
    rf"|\b(?:current branch is|on branch|switched to branch)\s+)"
    rf"[`'\"“]?(?P<branch>{_REF_WORD})(?!{_REF_CHARS})",
    re.I,
)
_PROPOSED = re.compile(r"建议|例如|示例|假设|如果|将会|计划|可以|待切换|\b(?:example|suppose|will|would)\b", re.I)
_AGENTS = {"codex", "claude_code", "pi", "dsh"}
_FILE_LIMIT_PER_AGENT = 100
_SCAN_SECONDS = 2.0


def is_branch_query(text: str) -> bool:
    """Recognize historical lookup requests without intercepting Git operations."""
    return bool(
        _BRANCH_QUESTION.search(text)
        and _HISTORY.search(text)
        and _QUESTION.search(text)
        and not _MUTATION.search(text)
        and not _GENERAL.search(text)
    )


def _window(text: str, now: datetime | None) -> tuple[float, float]:
    current = now if now is not None else datetime.now()
    yesterday = bool(re.search(r"昨天|昨[日早晚]|\byesterday\b", text, re.I))
    previous = 2 if "前天" in text else int(yesterday)
    date = current.date() - timedelta(days=previous)
    start = datetime.combine(date, time.min, current.tzinfo)
    end = datetime.combine(date + timedelta(days=1), time.min, current.tzinfo)
    if re.search(r"下午|午后|\bafternoon\b", text, re.I):
        start, end = start.replace(hour=12), start.replace(hour=18)
    elif re.search(r"上午|早上|今早|昨早|\bmorning\b", text, re.I):
        end = start.replace(hour=12)
    elif re.search(r"晚上|昨晚|今晚|\bevening\b", text, re.I):
        start = start.replace(hour=18)
    elif re.search(r"刚才|方才|刚刚|\bjust now\b", text, re.I) and not previous:
        return current.timestamp() - 2 * 3600, current.timestamp()
    elif not previous and not re.search(r"今天|今日|\btoday\b", text, re.I):
        return 0.0, current.timestamp()
    return start.timestamp(), min(end.timestamp(), current.timestamp())


def _keywords(text: str) -> list[str]:
    explicit = re.search(r"关键词\s*(?:是|为|[:：])\s*([^，。！？?]+)", text)
    quoted = re.findall(r"[`“「]([^`”」]+)[`”」]", text)
    if explicit:
        text = explicit.group(1)
    elif quoted:
        text = " ".join(quoted)
    else:
        text = re.sub(
            r"分支(?:名|名称)?\s*(?:在(?:哪里|哪儿|哪)?|(?:名)?叫(?:什么|啥)|是(?:什么|啥|哪个|哪条))|"
            r"(?:在\s*)?(?:哪个|哪条|什么)\s*(?:Git\s*)?分支(?:上)?|(?:Git\s*)?分支", " ", text, flags=re.I,
        )
        text = _HISTORY.sub(" ", text)
        text = re.sub(
            r"\b(?:please|find|where|which|what|was|is|did|use|used|git|branch|the|on|that|"
            r"task|ran|i|my|for|from|of|in|earlier|this|afternoon|morning|evening)\b",
            " ", text, flags=re.I,
        )
        phrases = []
        for phrase in re.split(r"[，。！？?、；;：:]", text):
            phrase = re.sub(
                r"^(?:\s*(?:请(?:问)?|帮我|替我|给我|我(?:们)?|能不能|能否|查询|查找|查一下|查下|"
                r"找一下|找找|看看|确认(?:一下)?|关于|的|(?:跑|做|处理|解决|修|改|开的|用)(?:的|了|过)))+",
                "", phrase,
            ).strip()
            phrase = re.sub(
                r"(?:\s*(?:的|那个|这个|那条|那件|这件|问题|任务|需求|工作|项目|会话|记录|"
                r"在|是|啊|吗|呢|在哪|哪里|哪儿|叫什么|哪一个|哪个|哪条))+\s*$", "", phrase,
            )
            phrases.append(phrase)
        text = " ".join(phrases)
    return list(dict.fromkeys(t.casefold() for t in re.findall(r"[^\W_][\w./+-]*", text)
                              if t.strip("./+-")))


def _epoch(value) -> float | None:
    try:
        if isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                value = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            stamp = value / 1000 if value >= 100_000_000_000 else float(value)
            if stamp > 0 and math.isfinite(stamp):
                return stamp
    except (ValueError, OSError, OverflowError):
        pass
    return None


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _workspace(value, root: str = "") -> str:
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        return ""
    path = os.path.join(root, value)
    return os.path.normpath(path) if os.path.isabs(path) else ""


def _branch(value) -> str:
    if not isinstance(value, str):
        return ""
    value = value.removeprefix("refs/heads/")
    if (
        len(value) <= 255 and re.fullmatch(_REF_WORD, value)
        and value not in {"HEAD", "@", "undefined", "null", "unknown"}
        and not value.startswith("-") and not value.endswith(".") and ".." not in value
        and all(part and not part.startswith(".") and not part.endswith(".lock") for part in value.split("/"))
    ):
        return value
    return ""


@dataclass(frozen=True)
class _Evidence:
    branch: str
    workspace: str
    timestamp: float
    label: str
    strength: int


@dataclass
class _Turn:
    timestamp: float | None = None
    prompt: str = ""
    title: str = ""
    excluded: bool = False
    evidence: list[_Evidence] = field(default_factory=list)


def _add(turn: _Turn, value, workspace: str, stamp: float | None, strength: int, label: str) -> None:
    branch = _branch(value)
    if branch and stamp is not None and not turn.excluded:
        turn.evidence.append(_Evidence(branch, workspace, stamp, label, strength))


def _metadata_branch(obj: dict):
    return obj.get("gitBranch") or obj.get("git_branch") or _dict(obj.get("git")).get("branch")


def _records(agent: str, path: Path, deadline: float):
    """Yield the native events while keeping malformed rows isolated."""
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            if agent == "dsh":
                record = _dict(_dict(json.load(stream)).get("record"))
                if not record:
                    return
                yield "meta", record, record
                messages = record.get("messages") or record.get("history")
                if isinstance(messages, list):
                    for message in messages:
                        if isinstance(message, dict):
                            yield "message", message, message
                return
            for line in stream:
                if monotonic() >= deadline:
                    break
                try:
                    event = _dict(json.loads(line))
                except ValueError:
                    continue
                kind = event.get("type")
                if not isinstance(kind, str):
                    continue
                if agent == "codex":
                    item = _dict(event.get("payload"))
                    if kind == "session_meta":
                        yield "meta", item, event
                    elif kind == "turn_context":
                        yield "context", item, event
                    elif kind == "response_item" and isinstance(item.get("type"), str):
                        yield item.get("type"), item, event
                    elif kind == "event_msg" and item.get("type") == "user_message":
                        yield "message", {"role": "user", "content": item.get("message") or item.get("text")}, event
                elif agent == "claude_code" and kind in {"user", "assistant"}:
                    yield "message", {**_dict(event.get("message")), "role": kind}, event
                elif agent == "pi" and kind == "session":
                    yield "meta", event, event
                elif agent == "pi" and kind == "message":
                    yield "message", _dict(event.get("message")), event
    except (OSError, ValueError, RecursionError):
        return


def _command(value, workspace: str) -> tuple[str, str] | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = {"command": value}
    args = _dict(value)
    raw = args.get("cmd") or args.get("command")
    if not isinstance(raw, str):
        return None
    cwd = _workspace(args.get("workdir") or args.get("cwd"), workspace) or workspace
    try:
        words = shlex.split(raw)
    except ValueError:
        return None
    if len(words) > 3 and words[0] == "cd" and words[2] == "&&":
        cwd = _workspace(words[1], cwd)
        words = words[3:]
    if not words or words[0] != "git":
        return None
    words = words[1:]
    if len(words) > 2 and words[0] == "-C":
        cwd = _workspace(words[1], cwd)
        words = words[2:]
    if words in (["branch", "--show-current"], ["symbolic-ref", "--short", "HEAD"],
                 ["symbolic-ref", "HEAD"], ["rev-parse", "--abbrev-ref", "HEAD"]):
        return "name", cwd
    if words in (["branch"], ["branch", "--list"]):
        return "list", cwd
    if words and words[0] == "status" and all(re.fullmatch(r"-[sb]+|--(?:short|branch|porcelain(?:=v[12])?)", w) for w in words[1:]):
        return "status", cwd
    return None


def _git_output(mode: str, value: str) -> str:
    if re.search(r"(?im)^(?:fatal:|error:|(?:process )?exited with code [1-9])", value):
        return ""
    if mode == "name":
        if re.match(r"^(?:Chunk ID|Wall time|Command):", value):
            wrapper = re.search(r"(?mi)^(?:Final output|Output):\s*", value)
            value = value[wrapper.end():] if wrapper else ""
        return _branch(value.strip())
    for line in value.splitlines():
        if mode == "list" and line.startswith("* "):
            return _branch(line[2:].strip())
        if mode == "status":
            for marker in ("On branch ", "## No commits yet on ", "## Initial commit on ", "# branch.head ", "## "):
                if line.startswith(marker):
                    return _branch(line[len(marker):].split("...", 1)[0])
    return ""


def _tool_value(value) -> str:
    if isinstance(value, dict):
        if value.get("isError") or value.get("is_error") or value.get("exit_code") not in (None, 0):
            return ""
        value = value.get("stdout") or value.get("output") or value.get("content")
        if isinstance(value, dict):
            return _tool_value(value)
    if isinstance(value, str) and value.lstrip().startswith("{"):
        try:
            envelope = json.loads(value)
        except ValueError:
            pass
        else:
            if isinstance(envelope, dict):
                return _tool_value(envelope)
    return agent_sessions._extract_text_content(value)


def _title(prompt: str) -> str:
    title = " ".join(prompt.splitlines()[0].split())
    if re.search(r"(?i)\b(?:password|token|secret|api[_ -]?key|cookie)\b\s*[:=]|"
                 r"\b(?:sk|ghp|gho|ghu|github_pat)[_-][A-Za-z0-9_-]{16,}|https?://[^\s]*[@?]", title):
        return ""
    return title[:100]


def reported_branches(text):
    prose = re.sub(r"```[\s\S]*?(?:```|$)", "", text)
    for line in prose.splitlines():
        if not _PROPOSED.search(line):
            for match in _REPORTED_BRANCH.finditer(line.replace("**", "")):
                branch = _branch(match.group("branch").rstrip("."))
                if branch:
                    yield branch


def _read(agent: str, path: Path, deadline: float) -> tuple[str, list[_Turn]]:
    session_id = ""
    workspace = ""
    turns: list[_Turn] = []
    turn = _Turn()
    calls: dict[str, tuple[_Turn, str, str]] = {}
    for kind, item, event in _records(agent, path, deadline):
        if monotonic() >= deadline:
            break
        stamp = _epoch(item.get("timestamp") or event.get("timestamp") or
                       (item.get("createdAt") or item.get("created_at") if kind == "meta" else None))
        if kind == "meta":
            session_id = item.get("id") or item.get("session_id") or session_id
            turn.timestamp = stamp or turn.timestamp
            turn.title = _title(item["title"]) if isinstance(item.get("title"), str) and item["title"].strip() else ""
        elif agent == "claude_code":
            session_id = event.get("sessionId") or session_id
        workspace = _workspace(item.get("cwd") or event.get("cwd")) or workspace
        role = item.get("role") if kind == "message" else ""
        content = item.get("content")
        chat = agent_sessions._extract_text_content(content) if role in ("user", "assistant") else ""
        if role == "user" and chat and not agent_sessions._is_noise_user_message(chat):
            if chat != turn.prompt:
                if turn.prompt:
                    turns.append(turn)
                    turn = _Turn()
                turn.prompt = chat[:120_000]
                turn.title = turn.title or _title(chat)
                turn.timestamp = stamp or turn.timestamp
                turn.excluded = is_branch_query(chat)
                if turn.excluded:
                    turn.evidence.clear()

        when = stamp or turn.timestamp
        meta_branch = _metadata_branch(item) or _metadata_branch(event)
        if kind in {"meta", "context"}:
            meta_branch = meta_branch or item.get("branch")
        if kind in {"meta", "context", "message"} and meta_branch:
            _add(turn, meta_branch, workspace, when, 2, "会话元数据")
        if role == "assistant" and chat and not turn.excluded:
            for branch in reported_branches(chat):
                _add(turn, branch, workspace, when, 1, "助手消息明确记录")

        # Native call IDs bind recorded stdout to its exact command and working directory.
        blocks = content if kind == "message" and isinstance(content, list) else []
        if kind in {"function_call", "function_call_output"}:
            blocks = [item]
        elif role in ("toolResult", "tool"):
            blocks = [item]
        for block in blocks:
            block = _dict(block)
            btype = block.get("type") or role
            if btype in ("function_call", "tool_use", "toolCall"):
                key = block.get("call_id") or block.get("id")
                if block.get("name") not in ("exec_command", "Bash", "bash", "terminal", "shell"):
                    continue
                call = _command(block.get("arguments") or block.get("input"), workspace)
                if call and isinstance(key, str):
                    calls[key] = turn, *call
            elif btype in ("function_call_output", "tool_result", "toolResult", "tool"):
                key = block.get("call_id") or block.get("tool_use_id") or block.get("toolCallId") or block.get("tool_call_id")
                if isinstance(key, str) and key in calls:
                    origin, mode, cwd = calls.pop(key)
                    branch = _git_output(mode, _tool_value(block))
                    _add(origin, branch, cwd, stamp or origin.timestamp, 3, "Git 命令输出")
    if turn.prompt or turn.evidence:
        turns.append(turn)
    return session_id if isinstance(session_id, str) else "", turns


def _candidate_files():
    by_agent: dict[str, list[tuple[str, str, Path]]] = {}
    for agent, name, path, _mtime in agent_sessions._iter_session_files():
        if agent not in _AGENTS or (agent == "claude_code" and "subagents" in path.parts):
            continue
        files = by_agent.setdefault(agent, [])
        if len(files) < _FILE_LIMIT_PER_AGENT:
            files.append((agent, name, path))
    for batch in zip_longest(*by_agent.values()):
        yield from (file for file in batch if file is not None)


def search(text: str, *, now: datetime | None = None, limit: int = 5) -> list[dict]:
    """Return ranked, time-bounded branch evidence without querying working trees."""
    start, end = _window(text, now)
    if start >= end or limit <= 0:
        return []
    keywords = _keywords(text)
    matches: dict[tuple[str, str, str, str], tuple[tuple[int, float], dict]] = {}
    files = list(_candidate_files())
    deadline = monotonic() + _SCAN_SECONDS
    for agent, name, path in files:
        if monotonic() >= deadline:
            break
        session_id, turns = _read(agent, path, deadline)
        if not _SESSION_ID.fullmatch(session_id):
            continue
        for turn in turns:
            evidence_by_workspace: dict[str, list[_Evidence]] = {}
            for evidence in turn.evidence:
                if start <= evidence.timestamp < end:
                    evidence_by_workspace.setdefault(evidence.workspace, []).append(evidence)
            for evidence_list in evidence_by_workspace.values():
                strongest = max(e.strength for e in evidence_list)
                for evidence in evidence_list:
                    if evidence.strength != strongest:
                        continue
                    corpus = " ".join((turn.prompt, turn.title, evidence.workspace, evidence.branch)).casefold()
                    if any(keyword not in corpus for keyword in keywords):
                        continue
                    key = agent, session_id, evidence.workspace, evidence.branch
                    rank = evidence.strength, evidence.timestamp
                    if key in matches and matches[key][0] >= rank:
                        continue
                    matches[key] = rank, {
                        "agent": agent,
                        "agent_name": name,
                        "session_id": session_id,
                        "url": agent_sessions.session_viewer_url(agent, session_id),
                        "branch": evidence.branch,
                        "workspace": evidence.workspace,
                        "title": turn.title,
                        "timestamp": evidence.timestamp,
                        "evidence": evidence.label,
                    }
    return [row for _, row in sorted(matches.values(), key=lambda item: item[0], reverse=True)[:limit]]
