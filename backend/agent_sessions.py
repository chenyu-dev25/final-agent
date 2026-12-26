"""Unified cross-agent local session discovery, search, and transcript reader.

Discovers local sessions across installed agents on this machine:
- codex       (~/.codex/sessions/**/*.jsonl)
- claude_code (~/.claude/projects/**/*.jsonl)
- pi          (~/.pi/agent/sessions/**/*.jsonl + FA task workspaces)
- dsh         (~/.dsh/storages/*/sessions/*.json)

Read-only, privacy-preserving (all scanning stays local), with mtime-based
in-memory caching for fast search by the Main Router (`orchestrator_read`).
"""
from __future__ import annotations

import html
import json
import os
import re
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Optional

import adapters

_SYSTEM_NOISE_PREFIXES = (
    "<environment_context>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "# AGENTS.md instructions",
    "<user_instructions>",
    "You are ",
    "[HOST ·",
)

_MAX_FILE_BYTES = 25 * 1024 * 1024
# Full reads and native resume retain their original limits. Search can sample
# two oversized Codex tails, spending at most one normal file budget on each.
_MAX_DIRECT_CODEX_BYTES = 128 * 1024 * 1024
_MAX_CODEX_TAILS = 2
_MAX_CODEX_RECORD = 256 * 1024
_CREDENTIAL = re.compile(
    r"""(?:password|passwd|secret|token|cookie|authorization|api[_ -]?key|密码|密钥|令牌|口令)["']?\s*[:=：]"""
    r"|\b(?:bearer|basic)\s+[a-z0-9+._~/-]{8,}|-----BEGIN [^\n]*PRIVATE KEY-----|https?://[^\s/]+@"
    r"|\b(?:AKIA[A-Z0-9]{16}|eyJ[\w-]+\.[\w-]+\.[\w-]+)\b"
    r"|\b(?:sk|gh[pousr]|github_pat|xox[baprs])[-_][a-z0-9_-]{12,}", re.I,
)
_cache_lock = threading.Lock()
# path_str -> (mtime_ns, size, parsed_summary_dict)
_summary_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}


@dataclass
class SessionTurn:
    role: str       # "user" | "assistant"
    text: str
    timestamp: str = ""


def _extract_text_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, str):
                if blk.strip():
                    parts.append(blk.strip())
            elif isinstance(blk, dict):
                btype = str(blk.get("type") or "")
                if btype in ("text", "input_text", "output_text", ""):
                    t = blk.get("text")
                    if isinstance(t, str) and t.strip():
                        parts.append(t.strip())
        return "\n".join(parts).strip()
    return ""


def _is_noise_user_message(text: str) -> bool:
    s = (text or "").lstrip()
    if not s:
        return True
    for pref in _SYSTEM_NOISE_PREFIXES:
        if s.startswith(pref):
            return True
    return False


def _agent_roots() -> list[tuple[str, str, list[Path]]]:
    """Return (agent_id, display_name, root_paths) for all known local agents."""
    home = Path.home()
    out_dir = Path(adapters.out_base()).expanduser()
    return [
        ("codex", "Codex", [home / ".codex" / "sessions"]),
        ("claude_code", "Claude Code", [home / ".claude" / "projects"]),
        ("pi", "Pi", [home / ".pi" / "agent" / "sessions", out_dir]),
        ("dsh", "DSH", [home / ".dsh" / "storages"]),
    ]


_AGENT_ALIASES: dict[str, str] = {
    "codex": "codex",
    "claude": "claude_code",
    "claude_code": "claude_code",
    "claude-code": "claude_code",
    "claude code": "claude_code",
    "claudecode": "claude_code",
    "pi": "pi",
    "dsh": "dsh",
}

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_URI_REF_RE = re.compile(
    r"(?:(?P<scheme>codex|claude-code|claude_code|claude|pi|dsh)://(?:(?:threads|sessions|session|code|chat|conversations)/)?(?P<uid>[A-Za-z0-9._-]+))",
    re.IGNORECASE,
)
_VIEWER_URL_RE = re.compile(
    r"/session/(?P<agent>[A-Za-z0-9_-]+)/(?P<sid>[A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
_CLAUDE_WEB_RE = re.compile(
    r"https?://claude\.ai/(?:code|chat)/(?P<sid>[A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
_CLI_RESUME_RE = re.compile(
    r"\b(?P<cli>codex|claude)\s+(?:--resume|-r|resume)\s+(?P<sid>[A-Za-z0-9._-]+)",
    re.IGNORECASE,
)


def normalize_agent_id(agent: str) -> str:
    s = (agent or "").strip().lower()
    return _AGENT_ALIASES.get(s, s)


def parse_session_ref(ref: str, agent: str = "") -> tuple[str, str]:
    """Extract (agent_id, clean_session_id) from raw IDs, URIs, URLs, or resume commands.

    Supports:
    - codex://threads/<uuid>, codex://sessions/<uuid>, `codex resume <uuid>`
    - claude://sessions/<uuid>, claude://threads/<uuid>, claude-code://<uuid>,
      https://claude.ai/code/<id>, `claude --resume <uuid>`, `claude -r <uuid>`
    - pi://sessions/<id>, dsh://sessions/<id>
    - Local viewer URLs: http://127.0.0.1:<port>/session/<agent>/<session_id>
    - Local session file paths: ~/.codex/.../rollout-...-<uuid>.jsonl, ~/.claude/.../<uuid>.jsonl
    """
    raw = (ref or "").strip().strip("`\"'<>")
    agent_hint = normalize_agent_id(agent)
    if not raw:
        return agent_hint, ""

    m = _VIEWER_URL_RE.search(raw)
    if m:
        return agent_hint or normalize_agent_id(m.group("agent")), m.group("sid").strip()

    m = _URI_REF_RE.search(raw)
    if m:
        return agent_hint or normalize_agent_id(m.group("scheme")), m.group("uid").strip()

    m = _CLAUDE_WEB_RE.search(raw)
    if m:
        return agent_hint or "claude_code", m.group("sid").strip()

    m = _CLI_RESUME_RE.search(raw)
    if m:
        return agent_hint or normalize_agent_id(m.group("cli")), m.group("sid").strip()

    # Local path like ~/.claude/projects/.../<uuid>.jsonl or ~/.codex/.../rollout-...-<uuid>.jsonl
    if "/" in raw or raw.endswith((".jsonl", ".json")):
        if not agent_hint:
            low = raw.lower()
            if "/.codex/" in low:
                agent_hint = "codex"
            elif "/.claude/" in low:
                agent_hint = "claude_code"
            elif "/.pi/" in low:
                agent_hint = "pi"
            elif "/.dsh/" in low:
                agent_hint = "dsh"
        stem = Path(raw).stem
        um = _UUID_RE.search(stem)
        return agent_hint, (um.group(0) if um else stem)

    return agent_hint, raw


def _named_session(path: Path, agent: str, sid: str) -> bool:
    stem = path.stem
    if stem == sid or stem.endswith(("-" + sid, "_" + sid)):
        return True
    # Resumed Codex rollouts can have a second UUID appended to the thread ID.
    return (agent == "codex" and bool(_UUID_RE.fullmatch(sid))
            and stem.partition("_")[0].endswith("-" + sid))


def _iter_session_files(agent_filter: str = "", *, direct_id: str = "",
                        recent_codex: bool = False) -> list[tuple[str, str, Path, float]]:
    af = normalize_agent_id(agent_filter)
    files: list[tuple[str, str, Path, float]] = []
    for agent_id, display, roots in _agent_roots():
        if af and af not in (agent_id, display.lower()):
            continue
        for root in roots:
            if not root.exists():
                continue
            if agent_id == "dsh":
                pattern = "**/sessions/*.json"
            elif agent_id == "pi" and root == Path(adapters.out_base()).expanduser():
                pattern = "task-*/sessions/*.jsonl"
            else:
                pattern = "**/*.jsonl"
            try:
                for p in root.glob(pattern):
                    if p.is_symlink() or not p.is_file():
                        continue
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    limit = _MAX_FILE_BYTES
                    if direct_id and agent_id == "codex" and _named_session(p, agent_id, direct_id):
                        limit = _MAX_DIRECT_CODEX_BYTES
                    if st.st_size == 0:
                        continue
                    if st.st_size > limit:
                        if not recent_codex or agent_id != "codex":
                            continue
                        if direct_id and not _named_session(p, agent_id, direct_id):
                            continue
                        if p.resolve() != root.resolve() / p.relative_to(root):
                            continue
                    files.append((agent_id, display, p, st.st_mtime))
            except OSError:
                continue
    files.sort(key=lambda x: x[3], reverse=True)
    return files


def _codex_window(fh: BinaryIO, end: int, skip: bool) -> Iterator[SessionTurn]:
    """Bound both the read and individual records, including a split first line."""
    while fh.tell() < end:
        line = fh.readline(min(end - fh.tell(), _MAX_CODEX_RECORD))
        if not line:
            break
        discard = skip
        skip = not line.endswith(b"\n") and fh.tell() < end
        # The event_msg mirror has no role and duplicates the response_item.
        if discard or skip or b'"response_item"' not in line[:200]:
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or row.get("type") != "response_item":
            continue
        msg = row.get("payload")
        if not isinstance(msg, dict) or msg.get("type") != "message":
            continue
        role = msg.get("role")
        if role != "user" and not (role == "assistant" and msg.get("phase") == "final_answer"):
            continue
        if msg.get("status") not in (None, "completed"):
            continue
        text = _extract_text_content(msg.get("content"))
        if not text or _CREDENTIAL.search(text):
            continue
        if role == "user" and (_is_noise_user_message(text) or text.startswith((
                "<turn_aborted>", "<send_user_message_question_reply>", "<subagent_notification>"))):
            continue
        timestamp = str(row.get("timestamp") or "")
        yield SessionTurn(role, text, "" if _CREDENTIAL.search(timestamp) else timestamp)


def _recent_codex(path: Path, *, header_only: bool = False, full: bool = False) -> dict[str, Any]:
    """Read only complete visible messages. Never interpret a tail as a new session."""
    try:
        if path.is_symlink():
            return {}
        with path.open("rb") as fh:
            first = fh.readline(_MAX_CODEX_RECORD)
            meta = json.loads(first)
            if not isinstance(meta, dict) or meta.get("type") != "session_meta":
                return {}
            payload = meta.get("payload")
            if not isinstance(payload, dict):
                return {}
            source = payload.get("source")
            if isinstance(source, dict) and "subagent" in source:
                return {}
            sid = str(payload.get("id") or payload.get("session_id") or "")
            if not _UUID_RE.fullmatch(sid) or not _named_session(path, "codex", sid):
                return {}
            cwd = str(payload.get("cwd") or "")
            result = dict(session_id=sid, declared_id=sid, cwd="" if _CREDENTIAL.search(cwd) else cwd,
                          turns=[])
            if header_only:
                return result
            size = os.fstat(fh.fileno()).st_size
            complete = full and size <= _MAX_DIRECT_CODEX_BYTES
            budget = _MAX_DIRECT_CODEX_BYTES if complete else _MAX_FILE_BYTES
            offset = max(len(first), size - budget + len(first))
            fh.seek(offset)
            turns = _codex_window(fh, size, skip=offset > len(first))
            result["turns"] = list(turns if complete else deque(turns, maxlen=400))
            result["partial"] = not complete
            return result
    except (OSError, ValueError, RecursionError):
        return {}


def _parse_session_file(agent_id: str, path: Path, *, max_turns: int | None = 200) -> dict[str, Any]:
    """Parse a session file into metadata + clean user/assistant turns."""
    session_id = ""
    cwd = ""
    turns: list[SessionTurn] = []

    if agent_id == "dsh" and path.suffix == ".json":
        try:
            raw = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            raw = {}
        rec = raw.get("record") if isinstance(raw, dict) else {}
        if isinstance(rec, dict):
            session_id = str(rec.get("id") or "")
            cwd = str(rec.get("cwd") or "")
            msgs = rec.get("messages") or rec.get("history") or []
            if isinstance(msgs, list):
                for m in msgs[:max_turns]:
                    if not isinstance(m, dict):
                        continue
                    role = str(m.get("role") or "")
                    if role in ("user", "assistant"):
                        txt = _extract_text_content(m.get("content"))
                        if txt and (role == "assistant" or not _is_noise_user_message(txt)):
                            turns.append(SessionTurn(role=role, text=txt, timestamp=str(m.get("timestamp") or "")))
        return {"session_id": session_id or path.stem, "declared_id": session_id, "cwd": cwd, "turns": turns}

    # JSONL formats: codex / claude_code / pi
    try:
        with path.open(encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                s = line.strip()
                if not s or not s.startswith("{"):
                    continue
                try:
                    obj = json.loads(s)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                otype = str(obj.get("type") or "")
                ts = str(obj.get("timestamp") or "")

                if agent_id == "codex":
                    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                    if otype == "session_meta":
                        sid = payload.get("id") or payload.get("session_id")
                        if sid:
                            session_id = str(sid)
                        if payload.get("cwd"):
                            cwd = str(payload.get("cwd"))
                    elif otype == "turn_context" and payload.get("cwd") and not cwd:
                        cwd = str(payload.get("cwd"))
                    elif otype == "response_item" and payload.get("type") == "message":
                        role = str(payload.get("role") or "")
                        if role in ("user", "assistant"):
                            txt = _extract_text_content(payload.get("content"))
                            if txt and (role == "assistant" or not _is_noise_user_message(txt)):
                                turns.append(SessionTurn(role=role, text=txt, timestamp=ts))
                    elif otype == "event_msg" and payload.get("type") == "user_message":
                        txt = _extract_text_content(payload.get("message") or payload.get("text"))
                        if txt and not _is_noise_user_message(txt):
                            if not turns or turns[-1].role != "user" or turns[-1].text != txt:
                                turns.append(SessionTurn(role="user", text=txt, timestamp=ts))

                elif agent_id == "claude_code":
                    if obj.get("sessionId"):
                        session_id = str(obj["sessionId"])
                    if obj.get("cwd") and not cwd:
                        cwd = str(obj["cwd"])
                    if otype in ("user", "assistant"):
                        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                        txt = _extract_text_content(msg.get("content"))
                        if txt and (otype == "assistant" or not _is_noise_user_message(txt)):
                            turns.append(SessionTurn(role=otype, text=txt, timestamp=ts))

                elif agent_id == "pi":
                    if otype == "session":
                        if obj.get("id"):
                            session_id = str(obj["id"])
                        if obj.get("cwd"):
                            cwd = str(obj["cwd"])
                    elif otype == "message":
                        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                        role = str(msg.get("role") or "")
                        if role in ("user", "assistant"):
                            txt = _extract_text_content(msg.get("content"))
                            if txt and (role == "assistant" or not _is_noise_user_message(txt)):
                                turns.append(SessionTurn(role=role, text=txt, timestamp=ts))

                if max_turns is not None and len(turns) >= max_turns:
                    break
    except OSError:
        pass

    return {"session_id": session_id or path.stem, "declared_id": session_id, "cwd": cwd, "turns": turns}


def _get_cached_summary(agent_id: str, display: str, path: Path) -> dict[str, Any]:
    key = str(path)
    try:
        st = path.stat()
    except OSError:
        return {}
    with _cache_lock:
        hit = _summary_cache.get(key)
        if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            return hit[2]

    recent = agent_id == "codex" and st.st_size > _MAX_FILE_BYTES
    parsed = _recent_codex(path) if recent else _parse_session_file(agent_id, path, max_turns=120)
    if not parsed or (recent and not parsed["turns"]):
        return {}
    turns: list[SessionTurn] = parsed["turns"]
    first_user = next((t.text for t in turns if t.role == "user"), "")
    title = first_user.splitlines()[0][:80] if first_user else path.stem[:60]
    # Compact searchable corpus of all user + assistant turns (capped at 120KB per session)
    corpus = "\n".join(t.text for t in turns)
    corpus = corpus[-120_000:] if recent else corpus[:120_000]
    summary = {
        "agent": agent_id,
        "agent_name": display,
        "session_id": parsed["session_id"],
        "title": title,
        "cwd": parsed["cwd"],
        "path": str(path),
        "turn_count": len(turns),
        "updated_at": st.st_mtime,
        "size_bytes": st.st_size,
        "_corpus": corpus,
        "partial": recent,
    }
    with _cache_lock:
        _summary_cache[key] = (st.st_mtime_ns, st.st_size, summary)
    return summary


def _tokenize_query(query: str) -> list[str]:
    q = (query or "").strip()
    if not q:
        return []
    # Split on whitespace and common Chinese/English punctuation while keeping meaningful tokens
    raw_tokens = [t.strip() for t in re.split(r"[\s,，。！？、;；:：/]+", q) if t.strip()]
    tokens: list[str] = []
    for tok in raw_tokens:
        if tok not in tokens:
            tokens.append(tok)
    return tokens


def _make_snippet(corpus: str, terms: list[str], radius: int = 90) -> str:
    if not corpus:
        return ""
    low = corpus.lower()
    pos = -1
    for term in terms:
        idx = low.find(term.lower())
        if idx >= 0:
            pos = idx
            break
    if pos < 0:
        return corpus[: radius * 2].replace("\n", " ")
    start = max(0, pos - radius)
    end = min(len(corpus), pos + radius * 2)
    snip = corpus[start:end].replace("\n", " ").strip()
    if start > 0:
        snip = "…" + snip
    if end < len(corpus):
        snip = snip + "…"
    return snip


_default_base_url = "http://127.0.0.1:8765"


def set_default_base_url(url: str) -> None:
    global _default_base_url
    if url:
        _default_base_url = url.rstrip("/")


def session_viewer_url(agent: str, session_id: str, base_url: Optional[str] = None) -> str:
    b = (base_url or _default_base_url).rstrip("/")
    return f"{b}/session/{agent}/{session_id}"


def list_installed_agents(recent_ids: set[str] | None = None) -> list[dict[str, Any]]:
    # Include already validated large sessions without scanning more tails. A
    # resumed thread may also have an older, smaller rollout with the same ID.
    counts: dict[str, int] = {}
    codex = set(recent_ids or ())
    for agent_id, _, path, _ in _iter_session_files():
        if agent_id == "codex":
            codex.add(parse_session_ref(path.name)[1])
        else:
            counts[agent_id] = counts.get(agent_id, 0) + 1
    counts["codex"] = len(codex)
    out = []
    for agent_id, display, roots in _agent_roots():
        exists = any(r.exists() for r in roots)
        out.append({
            "agent": agent_id,
            "name": display,
            "available": exists,
            "session_count": counts.get(agent_id, 0),
        })
    return out


def search_sessions(
    query: str = "",
    *,
    agent: str = "",
    limit: int = 12,
    base_url: Optional[str] = None,
) -> dict[str, Any]:
    """Search or list sessions across all installed local agents."""
    q_raw = (query or "").strip()
    # Fast-path: direct URI / resume command / UUID lookup (e.g. codex://threads/<uuid>, claude://sessions/<uuid>)
    if q_raw and (
        _URI_REF_RE.search(q_raw)
        or _VIEWER_URL_RE.search(q_raw)
        or _CLAUDE_WEB_RE.search(q_raw)
        or _CLI_RESUME_RE.search(q_raw)
        or _UUID_RE.fullmatch(q_raw)
    ):
        direct = find_session_file(q_raw, agent=agent, recent_codex=True)
        if direct is not None:
            d_agent, d_display, d_path = direct
            info = _get_cached_summary(d_agent, d_display, d_path)
            if info:
                item = {
                    "agent": info["agent"],
                    "agent_name": info["agent_name"],
                    "session_id": info["session_id"],
                    "title": info["title"],
                    "cwd": info["cwd"],
                    "turn_count": info["turn_count"],
                    "partial": info["partial"],
                    "updated_at": info["updated_at"],
                    "snippet": (info.get("title") or "")[:160],
                    "url": session_viewer_url(info["agent"], info["session_id"], base_url=base_url),
                }
                return {
                    "agents": list_installed_agents({info["session_id"]} if info["partial"] else None),
                    "query": query,
                    "total_matched": 1,
                    "sessions": [item],
                }

        # ID lookup must never fall through to searching mentions in unrelated sessions.
        return {"agents": list_installed_agents(), "query": query, "total_matched": 0, "sessions": []}

    files = _iter_session_files(agent_filter=agent, recent_codex=True)
    terms = _tokenize_query(query)
    scored: list[tuple[int, float, dict[str, Any]]] = []

    # Cap scan to most recent 250 files for sub-second responsiveness
    tails = 0
    recent_ids: set[str] = set()
    matched_codex: set[str] = set()
    for agent_id, display, path, mtime in files[:250]:
        try:
            recent = agent_id == "codex" and path.stat().st_size > _MAX_FILE_BYTES
        except OSError:
            continue
        if recent:
            if tails >= _MAX_CODEX_TAILS:
                continue
            tails += 1
        elif terms:
            # Fast raw pre-filter before full JSONL parse if not yet cached
            key = str(path)
            with _cache_lock:
                cached = key in _summary_cache
            if not cached:
                try:
                    with path.open("rb") as fh:
                        raw_txt = fh.read(_MAX_FILE_BYTES).decode("utf-8", errors="ignore").lower()
                except OSError:
                    continue
                if not any(t.lower() in raw_txt for t in terms):
                    continue
        info = _get_cached_summary(agent_id, display, path)
        if not info:
            continue
        if info["partial"]:
            recent_ids.add(info["session_id"])
        corpus = info.get("_corpus") or ""
        if terms:
            low = corpus.lower()
            title_low = (info.get("title") or "").lower()
            matched = [t for t in terms if t.lower() in low or t.lower() in title_low]
            if not matched:
                continue
            # Prefer sessions matching ALL terms and matching in actual conversation turns
            score = len(matched) * 100 + (50 if len(matched) == len(terms) else 0)
            for t in matched:
                score += min(10, low.count(t.lower()))
            snippet = _make_snippet(corpus, matched)
        else:
            score = 1
            snippet = (info.get("title") or "")[:140]

        # Resumed rollouts may repeat the same visible turns under one thread.
        if agent_id == "codex":
            if info["session_id"] in matched_codex:
                continue
            matched_codex.add(info["session_id"])
        item = {
            "agent": info["agent"],
            "agent_name": info["agent_name"],
            "session_id": info["session_id"],
            "title": info["title"],
            "cwd": info["cwd"],
            "turn_count": info["turn_count"],
            "partial": info["partial"],
            "updated_at": info["updated_at"],
            "snippet": snippet,
            "url": session_viewer_url(info["agent"], info["session_id"], base_url=base_url),
        }
        scored.append((score, mtime, item))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    lim = max(1, min(int(limit or 12), 50))
    return {
        "agents": list_installed_agents(recent_ids),
        "query": query,
        "total_matched": len(scored),
        "sessions": [x[2] for x in scored[:lim]],
    }


def _codex_indexed_rollout(sid: str) -> Optional[Path]:
    """Only resolve ambiguity among scanned files. Never open a path from the index."""
    index = Path.home() / ".codex" / "state_5.sqlite"
    if not _UUID_RE.fullmatch(sid) or index.is_symlink() or not index.is_file():
        return None
    try:
        with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            rows = db.execute("SELECT rollout_path FROM threads WHERE id=? LIMIT 2", (sid,)).fetchall()
        if len(rows) == 1 and isinstance(rows[0][0], str):
            return Path(rows[0][0])
    except sqlite3.Error:
        pass
    return None


def find_session_file(session_id: str, agent: str = "", *,
                      recent_codex: bool = False) -> Optional[tuple[str, str, Path]]:
    hint, sid = parse_session_ref(session_id)
    requested = normalize_agent_id(agent)
    if not sid or (hint and requested and hint != requested):
        return None
    files = _iter_session_files(agent_filter=hint or requested, direct_id=sid, recent_codex=recent_codex)
    # File names are only hints. Never adopt a substring match or cross runtimes.
    named = [f for f in files if _named_session(f[2], f[0], sid)]
    matches = []
    for aid, display, path, _ in (named or files[:250]):
        # Claude subagent logs may share their parent's ID.
        if aid == "claude_code" and "subagents" in path.parts:
            continue
        try:
            recent = recent_codex and aid == "codex" and path.stat().st_size > _MAX_FILE_BYTES
        except OSError:
            continue
        info = _recent_codex(path, header_only=True) if recent else _parse_session_file(aid, path, max_turns=1)
        if info.get("session_id") == sid:
            matches.append((aid, display, path))
    if len(matches) == 1:
        return matches[0]
    if matches and all(aid == "codex" for aid, _, _ in matches):
        indexed = _codex_indexed_rollout(sid)
        for entry in matches:
            if entry[2] == indexed and _recent_codex(indexed, header_only=True).get("declared_id") == sid:
                return entry
    return None


def check_resume_request(text: str, sid: str, agent: str) -> str:
    """An external native session is executable only by explicit reference in this turn."""
    action = r"继续|接着|接手|接管|续聊|续接|续跑|恢复|\b(?:resume|continue)\b"
    if not re.search(action, text, re.I) or re.search(
            rf"(?:不要|别|不许|不用|无需|do not|don't)\s*(?:再)?(?:{action})|仅查看|只看|只查", text, re.I):
        raise ValueError("请明确指定要继续的原会话")
    if not re.search(r"(?<![a-zA-Z0-9_.-])" + re.escape(sid) + r"(?![a-zA-Z0-9_.-])", text):
        raise ValueError("请在本轮消息中提供完整会话 ID 或链接")
    hint, _ = parse_session_ref(text)
    if hint and agent and hint != agent:
        raise ValueError("请核对原会话所属的执行器")
    return hint or agent


class SessionUnavailable(ValueError):
    """The worker must not fall back to starting a new session."""


def pi_task_file(workspace: str, session_id: str) -> str:
    """Pi --session-id creates a new log on misses. Resume by verified path instead."""
    root = Path(workspace).resolve() / "sessions"
    matches = []
    if root.is_dir() and not root.is_symlink():
        for path in root.glob("*.jsonl"):
            if path.is_symlink() or not path.is_file():
                continue
            if path.stem != session_id and not path.stem.endswith(("_" + session_id, "-" + session_id)):
                continue
            meta = _parse_session_file("pi", path, max_turns=1)
            if meta["declared_id"] == session_id and meta["cwd"] and Path(meta["cwd"]).resolve() == root.parent:
                matches.append(path)
    if len(matches) != 1:
        raise SessionUnavailable("找不到唯一的原 Pi 会话文件，未启动新会话。请检查原目录或选择摘要交接。")
    return str(matches[0])


def native_source(ref: str, agent: str = "") -> dict:
    """Resolve only an exact, locally declared session and its original directory."""
    if normalize_agent_id(agent) == "antigravity":
        raise SessionUnavailable("请从已绑定的 FA 任务打开 Antigravity 会话")
    found = find_session_file(ref, agent)
    if not found:
        raise SessionUnavailable("没有唯一匹配的本机会话，请核对执行器和完整会话 ID")
    aid, _, path = found
    _, sid = parse_session_ref(ref)
    root = next(roots[0] for name, _, roots in _agent_roots() if name == aid)
    if not path.resolve().is_relative_to(root.resolve()):
        raise SessionUnavailable("只能接续执行器原始目录中的会话，FA 任务请用任务 ID")
    data = _parse_session_file(aid, path, max_turns=5)
    runtime = "claude" if aid == "claude_code" else aid
    if runtime not in ("pi", "codex", "claude", "dsh"):
        raise SessionUnavailable("该来源只支持读取历史，可明确要求用摘要交接")
    if data.get("declared_id") != sid or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", sid):
        raise SessionUnavailable("会话记录与原生 ID 不匹配")
    cwd = Path(data["cwd"])
    if not cwd.is_absolute() or not cwd.is_dir() or path.is_symlink():
        raise SessionUnavailable("原工作目录或会话文件不可用，未创建新任务")
    return {"runtime": runtime, "native_id": sid, "workspace": str(cwd.resolve()),
            "file": str(path.resolve())}


def read_session_log(
    session_id: str,
    *,
    agent: str = "",
    query: str = "",
    offset: Optional[int] = 0,
    limit: int = 24,
    full_view: bool = False,
    base_url: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    found = find_session_file(session_id, agent=agent, recent_codex=True)
    if found is None:
        return None
    agent_id, display, path = found
    try:
        recent = agent_id == "codex" and path.stat().st_size > _MAX_FILE_BYTES
    except OSError:
        return None
    if recent:
        parsed = _recent_codex(path, full=full_view)
        if parsed.get("declared_id") != parse_session_ref(session_id)[1]:
            return None
    else:
        parsed = _parse_session_file(agent_id, path, max_turns=None if full_view else 400)
    turns: list[SessionTurn] = parsed["turns"]
    terms = _tokenize_query(query)
    if terms:
        filtered = [t for t in turns if any(k.lower() in t.text.lower() for k in terms)]
        if filtered or recent:
            turns = filtered
    off = max(0, int(offset or 0))
    lim = max(1, min(int(limit or 24), 100))
    if offset is None and not full_view and parsed.get("partial"):
        off = max(0, len(turns) - lim)
    page = turns[off:] if full_view else turns[off : off + lim]
    return {
        "agent": agent_id,
        "agent_name": display,
        "session_id": parsed["session_id"],
        "cwd": parsed["cwd"],
        "path": str(path),
        "url": session_viewer_url(agent_id, parsed["session_id"], base_url=base_url),
        "total_turns": len(turns),
        "partial": parsed.get("partial", False),
        "offset": off,
        "turns": [
            {"role": t.role, "text": t.text if full_view else t.text[:2500], "timestamp": t.timestamp}
            for t in page
        ],
    }


def render_session_html(log: dict[str, Any]) -> str:
    """Render a clean, warm-ivory HTML viewer for any agent session transcript."""
    title = html.escape(f"{log['agent_name']} · {log['session_id']}")
    cwd = html.escape(log.get("cwd") or "")
    coverage = "仅显示近期可读取的对话" if log.get("partial") else "共"
    turns_html: list[str] = []
    for t in log.get("turns") or []:
        role = t["role"]
        role_label = "你" if role == "user" else log["agent_name"]
        cls = "u" if role == "user" else "a"
        body = html.escape(t["text"]).replace("\n", "<br>")
        ts = html.escape((t.get("timestamp") or "")[:19].replace("T", " "))
        turns_html.append(
            f'<article class="turn {cls}">'
            f'<div class="meta"><span class="role">{html.escape(role_label)}</span>'
            f'<span class="ts">{ts}</span></div>'
            f'<div class="body">{body}</div>'
            f'</article>'
        )
    body_html = "\n".join(turns_html) or '<p class="empty">暂无可显示的对话记录。</p>'
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
  :root {{ --bg:#FAF9F5; --card:#FFFFFF; --line:#EAE7DF; --text:#141413; --muted:#6B6860; --accent:#0E7478; --accent-soft:#E6F2F2; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:24px 28px 48px; background:var(--bg); color:var(--text); font:14px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC","SF Pro Text",sans-serif; }}
  .wrap {{ max-width:820px; margin:0 auto; }}
  .head {{ padding-bottom:16px; border-bottom:1px solid var(--line); margin-bottom:20px; }}
  .badge {{ display:inline-block; font:600 11px/1 ui-monospace,SFMono-Regular,Menlo,monospace; color:var(--accent); background:var(--accent-soft); padding:4px 9px; border-radius:999px; }}
  h1 {{ margin:10px 0 4px; font-size:18px; font-weight:700; word-break:break-all; }}
  .sub {{ font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace; color:var(--muted); }}
  .turn {{ background:var(--card); border:1px solid var(--line); border-radius:14px; padding:14px 16px; margin-bottom:12px; }}
  .turn.u {{ background:#F3F1EB; border-color:#E5E2D9; }}
  .meta {{ display:flex; justify-content:space-between; align-items:center; margin-bottom:6px; font-size:11.5px; color:var(--muted); }}
  .role {{ font-weight:600; color:var(--text); }}
  .turn.a .role {{ color:var(--accent); }}
  .body {{ white-space:pre-wrap; word-break:break-word; font-size:13.5px; }}
  .empty {{ color:var(--muted); }}
</style></head><body><div class="wrap">
  <header class="head">
    <span class="badge">{html.escape(log['agent_name'])}</span>
    <h1>{html.escape(log['session_id'])}</h1>
    <div class="sub">{cwd} · {coverage} {int(log.get('total_turns', 0))} 条消息</div>
  </header>
  {body_html}
</div></body></html>"""
