"""Read-only lookup for FA routing previews. Never opens a session or builds an index."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import lru_cache
from pathlib import Path
import hashlib
import json
import os
import re
import subprocess
import time
import unicodedata
import zlib

import agent_sessions

_BASE = Path.home() / "Library/Application Support/Final Agent/memex"
# The existing FA projection uses the macOS build of Memex 0.42.0.
_BINARY_HASH = "8ac10012723108f1e133cb0ad22d3e378b1ba59181f35f566229535020f32f3f"
_CONFIG = b"auto_index_on_search = false\nupdate_check = false\nembeddings = false\n"
_PROFILE = "(version 1)(allow default)(deny network*)(deny file-write*)"
_AGENTS = {"codex", "claude_code", "pi", "dsh"}
_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="fa-local-lookup")
_NOISE = set(("继续 接着 那个 一下 帮我 上次 一份 那份 之前 昨天 今天 原来 这个 给我 再把 再加 后来 帮忙 "
              "怎么 帮你 这是 里面 这次 同样 还有 可以 一次 那次 完了 好了 提到 做的 的那 的事 改下 找找 "
              "处理 当时 任务 conversation session assistant").split())
_STOP = _NOISE | set(("问题 原因 情况 办法 方便 重新 相关 应该 时间 看看 直接 需求 结果 信息 部分 测试 系统 方式 "
                      "流程 内容 我们 你们 工具 项目 功能 地方 时候 现在 这里 这样 消息 可能 已经 需要 逻辑 "
                      "上 下 再 给 去 加 改 查 看 进去 "
                      "user the from with that how what this then for and").split())
_WORDS = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*|[\u3400-\u9fff]+")
_PRIVATE = re.compile(
    r"(?:[/\\]|\b(?:api[_ -]?key|secret|password|access[_ -]?token)\s+\S{5,}|"
    r"\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|\b[A-Za-z0-9_+=-]{36,}\b)", re.I)
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,159}")


def _terms(text):
    """Keep tokenization identical to the salted FA projection."""
    tokens = set()
    for part in _WORDS.findall(unicodedata.normalize("NFKC", text).casefold()):
        if part.isascii():
            tokens.add(part)
            tokens.update(w for w in re.split(r"[._-]", part) if len(w) > 1)
        else:
            tokens.update(part[i:i + 2] for i in range(len(part) - 1))
    return tokens - _NOISE


def _encode(tokens, salt):
    return " ".join("w" + hashlib.blake2s(t.encode(), key=salt, digest_size=6).hexdigest()
                    for t in sorted(tokens))


def _env(root):
    return dict(HOME=str(root), PATH="/usr/bin:/bin", MEMEX_NO_UPDATE_CHECK="1",
                RAYON_NUM_THREADS="3", TMPDIR=str(root))


def _words(text):
    try:
        import Foundation as F
        value = F.NSString.stringWithString_(text)
        scheme = F.NSLinguisticTagSchemeLexicalClass
        tagger = F.NSLinguisticTagger.alloc().initWithTagSchemes_options_([scheme], 0)
        tagger.setString_(value)
        tags, ranges = tagger.tagsInRange_scheme_options_tokenRanges_(
            (0, value.length()), scheme, 0, None)
        return [(str(value.substringWithRange_(r.rangeValue())), str(tag))
                for tag, r in zip(tags, ranges)]
    except (ImportError, AttributeError, ValueError, TypeError):
        # The native file search also runs without PyObjC.
        chunks = re.split(r"[^一-鿿]+|帮我|查下|一下|昨天|今天|[把给的在是了和]", text)
        return [(s, "Noun") for s in chunks if 2 <= len(s) <= 18]


def _keywords(text):
    spans = {}

    def put(word, score):
        if 2 <= len(word) <= 45 and word.casefold() not in _STOP and word in text:
            spans[word] = max(spans.get(word, 0), score)

    for word in re.findall(r'[「“《`"]([^「」“”《》`"\n]{2,22})[」”》`"]', text):
        put(word, 6)
    for word in re.findall(r"[A-Za-z][A-Za-z0-9._-]{1,38}", text):
        put(word.strip(".-"), 3.15 + min(len(word), 15) * .1)
    words = _words(text)
    for i, (word, tag) in enumerate(words):
        if word in _STOP or not re.fullmatch("[一-鿿]+", word):
            continue
        if tag == "Noun":
            put(word, 2.2 + min(len(word), 5) * .45)
            if i:
                prev, pos = words[i - 1]
                if (pos in ("Verb", "Noun", "Adjective") and prev not in _STOP
                        and re.fullmatch("[一-鿿]+", prev)):
                    put(prev + word, 3.4 + .22 * min(6, len(prev + word)) + .8 * (len(word) == 1))
            if (i + 1 < len(words) and words[i + 1][1] == "Verb"
                    and re.fullmatch("[一-鿿]{2}", words[i + 1][0])):
                put(word + words[i + 1][0], 3.35)
        elif tag == "Verb":
            put(word, 1.2)
    chosen = []
    for word in sorted(spans, key=spans.get, reverse=True):
        if not any(word in other or other in word for other in chosen):
            chosen.append(word)
        if len(chosen) == 3:
            break
    return " ".join(chosen)


def _snapshot():
    base = _BASE
    pointer = base / "CURRENT"
    if not pointer.is_file() or pointer.is_symlink() or base.resolve() != base:
        return None
    name = pointer.read_text("ascii").strip()
    if not re.fullmatch(r"gen-[0-9a-f]{32}", name):
        return None
    root = base / name
    for folder in (base, root):
        info = folder.stat()
        if folder.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return None
    binary = base / "bin/memex"
    library = root / "library.bin"
    config = root / ".memex/config.toml"
    for path in (binary, library, config):
        if path.resolve() != path or not path.is_file():
            return None
    if config.read_bytes() != _CONFIG:
        return None
    return _load(binary, root, binary.stat().st_ctime_ns, library.stat().st_ctime_ns)


@lru_cache(maxsize=1)
def _load(binary, root, binary_stamp, library_stamp):
    if hashlib.sha256(binary.read_bytes()).hexdigest() != _BINARY_HASH:
        return None
    salt, library = json.loads(zlib.decompress((root / "library.bin").read_bytes()))
    if not isinstance(library, dict) or not re.fullmatch("[0-9a-f]{32}", salt):
        return None
    return binary, root, bytes.fromhex(salt), library


def _lookup(snapshot, tokens, deadline):
    binary, root, salt, library = snapshot
    # Only keyed tokens are visible in argv. The worker inherits no real HOME,
    # provider credentials, proxy config or write permissions.
    query = _encode(tokens, salt)
    command = ["/usr/bin/sandbox-exec", "-p", _PROFILE, str(binary), "--non-interactive",
               "--no-update-check", "search", query, "--mode", "lexical", "--limit", "5",
               "--unique-session", "--fields", "session_id,score,ts", "--root", str(root / ".memex")]
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError()
    raw = subprocess.run(command, cwd=root, env=_env(root), stdin=subprocess.DEVNULL, check=True,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=remaining).stdout
    hits = []
    for line in raw.splitlines()[:5]:
        item = json.loads(line)
        agent, sid, turns = library[item["session_id"]]
        stamp = datetime.fromisoformat(item["ts"].replace("Z", "+00:00")).timestamp()
        passages = [t for ts, role, t in turns if int(ts) == int(stamp) and role in ("user", "assistant")]
        evidence = max(passages, key=lambda t: len(tokens & _terms(t)), default="")
        if not tokens.intersection(_terms(evidence)):
            continue
        title = next((t for ts, role, t in turns if role == "user"), "")
        hits.append(dict(agent=agent, session_id=sid, title=title, snippet=evidence,
                         updated_at=max(row[0] for row in turns)))
    return hits


def _clip(text, width, terms):
    if not isinstance(text, str) or agent_sessions._CREDENTIAL.search(text) or _PRIVATE.search(text):
        return ""
    value = " ".join(text.split())
    low = value.casefold()
    # A complete phrase is more informative than the first matching bigram.
    pos = next((low.index(t) for t in terms if t in low), 0)
    start = max(0, pos - width // 3)
    return ("…" if start else "") + value[start:start + width] + ("…" if start + width < len(value) else "")


def _merge(full, focused, limit, terms):
    found = {}
    for row in [*full[:3], *focused, *full[3:]]:
        agent, sid = row["agent"], row["session_id"]
        if (agent not in _AGENTS or not isinstance(sid, str) or not _ID.fullmatch(sid)
                or agent_sessions._CREDENTIAL.search(sid) or (agent, sid) in found):
            continue
        title = _clip(row.get("title"), 90, ())
        snippet = _clip(row.get("snippet"), 170, terms)
        if not (title or snippet):
            continue
        found[agent, sid] = dict(agent=agent, session_id=sid, title=title, snippet=snippet,
                                 updated_at=int(row["updated_at"]))
        if len(found) == limit:
            break
    return list(found.values())


def search(text: str, limit: int = 5) -> dict:
    """Search the existing private FA projection or fall back to one local file scan."""
    deadline = time.monotonic() + 3.8
    text = text.strip()[:2000]
    limit = min(5, int(limit))
    tokens = _terms(text)
    if limit < 1 or len(text) < 2 or not tokens or agent_sessions._CREDENTIAL.search(text):
        return dict(engine="skipped", candidates=[])
    keywords = _keywords(text)
    focused = _terms(keywords)
    terms = [*keywords.casefold().split(), *sorted(tokens, key=lambda s: (-len(s), s))]
    try:
        snapshot = _snapshot()
        if snapshot:
            first = _POOL.submit(_lookup, snapshot, tokens, deadline)
            other = (_POOL.submit(_lookup, snapshot, focused, deadline)
                     if focused and focused != tokens else None)
            rows = first.result(timeout=max(0, deadline - time.monotonic()))
            extra = other.result(timeout=max(0, deadline - time.monotonic())) if other else []
            return dict(engine="memex", candidates=_merge(rows, extra, limit, terms))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError,
            subprocess.SubprocessError, zlib.error):
        pass
    if time.monotonic() >= deadline:
        return dict(engine="unavailable", candidates=[])
    # One OR query avoids scanning hundreds of the same files twice on cold start.
    try:
        rows = agent_sessions.search_sessions((text + " " + keywords).strip(), limit=10)["sessions"]
        return dict(engine="native", candidates=_merge(rows, [], limit, terms))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return dict(engine="unavailable", candidates=[])
