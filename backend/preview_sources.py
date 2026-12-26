"""Read the visible native turns for FA's local Memex projection.

No tool traces, system prompts, or raw transcript copies. Discovery never
follows symbolic links. Callers decide how to group repeated rollouts of a
thread, and whether to exclude child conversations from a search.
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Iterator

import agent_sessions as native
from preview_search import _ID as SID, _PRIVATE


def clean(text):
    # Never store tool calls, caller credentials or filesystem locations.
    if not text or native._CREDENTIAL.search(text) or native._is_noise_user_message(text):
        return ""
    text = re.sub(r"<system-reminder\b[^>]*>.*?(?:</system-reminder>|\Z)", " ", text, flags=re.S | re.I)
    text = text.rsplit("## My request:", 1)[-1].strip()
    if text.startswith(("<", "[HOST", "[system", "[tool", "{")):
        return ""
    return " ".join(line.strip() for line in text.splitlines() if not _PRIVATE.search(line)).strip()


def regular(path):
    return path.is_file() and not path.is_symlink() and path.resolve() == path.absolute()


def instant(value):
    try:
        if isinstance(value, str) and not value.isdigit():
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        seconds = float(value)
        return seconds / 1000 if seconds > 1e11 else seconds
    except (ValueError, TypeError, OSError, OverflowError):
        return 0


_MAX_LINE = 4 * 1024 * 1024
_MAX_TEXT = 6000


@dataclass(frozen=True)
class Source:
    agent: str
    path: Path = field(repr=False)
    meta: Path | None = field(default=None, repr=False)


@dataclass
class Session:
    agent: str
    sid: str = field(default="", repr=False)
    updated: float = 0.0
    messages: list[tuple[str, str]] = field(default_factory=list, repr=False)
    subagent: bool = False
    timestamps: list[float] = field(default_factory=list, repr=False)
    skipped_rows: int = 0

    def add(self, role: str, content, stamp) -> None:
        if role not in ("user", "assistant"):
            return
        text = clean(native._extract_text_content(content))
        if not text:
            return
        ts = instant(stamp)
        self.messages.append((role, text[:_MAX_TEXT]))
        self.timestamps.append(ts if math.isfinite(ts) and ts > 0 else 0.0)


def _paths(root: Path, pattern: str) -> Iterator[Path]:
    if not root.is_dir() or root.resolve() != root:
        return
    for p in sorted(root.glob(pattern)):
        if regular(p) and p.stat().st_size:
            yield p


def discover(home: Path, out_dir: Path) -> Iterator[Source]:
    """Yield one job per local transcript. No recovery from a guessed ID."""
    home = Path(home).expanduser().resolve()
    for folder in ("sessions", "archived_sessions"):
        for path in _paths(home / ".codex" / folder, "**/rollout-*.jsonl"):
            yield Source("codex", path)
    for path in _paths(home / ".claude/projects", "**/*.jsonl"):
        yield Source("claude_code", path)
    for path in _paths(home / ".pi/agent/sessions", "**/*.jsonl"):
        yield Source("pi", path)
    for path in _paths(Path(out_dir).expanduser().absolute(), "task-*/sessions/*.jsonl"):
        yield Source("pi", path)
    metas = {}
    for path in _paths(home / ".dsh/storages", "**/sessions/*.json"):
        if path.stem in metas:
            # Ambiguous metadata must not supply a title for another workspace.
            metas[path.stem] = None
        else:
            metas[path.stem] = path
    for path in _paths(home / ".dsh/sessions", "**/*.jsonl"):
        yield Source("dsh", path, metas.get(path.parent.name))


def _rows(stream: BinaryIO, session: Session) -> Iterator[dict]:
    while True:
        line = stream.readline(_MAX_LINE + 1)
        if not line:
            return
        if len(line) > _MAX_LINE:
            # Discard the whole overlong row, not the rest of the conversation.
            while line and not line.endswith(b"\n"):
                line = stream.readline(_MAX_LINE)
            session.skipped_rows += 1
            continue
        if session.agent == "codex":
            # Short-circuit repeated context dumps, usage events and tool traces.
            head = line[:384]
            if b'"session_meta"' not in head and b'"message"' not in head and b'"turn_context"' not in head:
                continue
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            session.skipped_rows += 1
            continue
        if isinstance(obj, dict):
            yield obj


def _mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def _dsh_metadata(session: Session, path: Path) -> None:
    if not regular(path) or path.stem != session.sid:
        raise ValueError("DSH 元数据与会话不匹配")
    with path.open("rb") as fh:
        raw = fh.read(_MAX_LINE + 1)
    if len(raw) > _MAX_LINE:
        session.skipped_rows += 1
        return
    rec = _mapping(_mapping(json.loads(raw)).get("record"))
    rows = _mapping(rec.get("rows"))
    session.subagent = bool(_mapping(_mapping(rows.get("subagent")).get("val")).get("identity"))


def _dsh_turn(session: Session, obj: dict) -> None:
    data = _mapping(obj.get("data"))
    stamp = obj.get("time")
    if obj.get("type") == "assistant/message":
        blocks = _mapping(data.get("message")).get("content")
        if isinstance(blocks, list) and any(_mapping(b).get("type") == "tool-call" for b in blocks):
            return
        session.add("assistant", blocks, stamp)
    elif obj.get("type") == "user/message":
        src = _mapping(data.get("source"))
        if src.get("kind") == "user":
            session.add("user", data.get("content"), stamp)
        elif src.get("kind") == "dsh-superagent" and src.get("form") == "relay":
            # Use only request text. Never index relay metadata or sender identities.
            text = native._extract_text_content(data.get("content"))
            try:
                card = _mapping(json.loads(text))
            except (ValueError, RecursionError):
                session.skipped_rows += 1
                return
            fields = (_mapping(card.get("trigger")).get("text"), card.get("text"), card.get("assignment"))
            session.add("user", "\n".join(x for x in fields if isinstance(x, str)), stamp)


def read(source: Source) -> Session | None:
    """Return safe visible turns, or None if empty/untrusted. Surface I/O failures."""
    path = source.path
    if not regular(path):
        return None
    agent = source.agent
    result = Session(agent, updated=path.stat().st_mtime)
    if agent == "claude_code":
        result.subagent = "subagents" in path.parts or path.name.startswith("agent-")
    elif agent == "dsh":
        result.sid = path.parent.name
        if source.meta:
            _dsh_metadata(result, source.meta)
    elif agent not in ("codex", "pi"):
        raise ValueError("未知会话来源")

    with path.open("rb") as stream:
        rows = _rows(stream, result)
        if agent == "dsh":
            header = next(rows, {})
            if header.get("id") != result.sid:
                return None
        for obj in rows:
            kind, stamp = obj.get("type"), obj.get("timestamp")
            if agent == "codex":
                payload = _mapping(obj.get("payload"))
                if kind == "session_meta":
                    sid = payload.get("id") or payload.get("session_id")
                    if not result.sid and isinstance(sid, str):
                        result.sid = sid
                    origin = payload.get("source")
                    result.subagent |= "subagent" in _mapping(origin) or origin == "subagent"
                elif kind == "response_item" and payload.get("type") == "message":
                    # event_msg mirrors these turns without dependable role information.
                    if payload.get("status") not in (None, "completed"):
                        continue
                    if payload.get("role") == "assistant" and payload.get("phase") not in (None, "final_answer"):
                        continue
                    result.add(payload.get("role"), payload.get("content"), stamp)
            elif agent == "claude_code":
                if kind not in ("user", "assistant") or obj.get("isMeta"):
                    continue
                # A branch can contain the parent's entire transcript followed
                # by metadata for the new file. Metadata cannot own those turns.
                declared = obj.get("sessionId")
                if isinstance(declared, str) and declared:
                    if not result.sid:
                        result.sid = declared
                    elif declared != result.sid:
                        if declared != path.stem:
                            continue
                        result.messages.clear()
                        result.timestamps.clear()
                        result.sid = declared
                result.add(kind, _mapping(obj.get("message")).get("content"), stamp)
            elif agent == "pi":
                if kind == "session":
                    if not result.sid and isinstance(obj.get("id"), str):
                        result.sid = obj["id"]
                elif kind == "message":
                    msg = _mapping(obj.get("message"))
                    result.add(msg.get("role"), msg.get("content"), stamp or msg.get("timestamp"))
            else:
                _dsh_turn(result, obj)

    if not SID.fullmatch(result.sid) or native._CREDENTIAL.search(result.sid) or not result.messages:
        return None
    if agent == "codex":
        if not native._named_session(path, agent, result.sid):
            return None
    return result
