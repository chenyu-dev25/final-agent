"""FA artifacts —— 本轮真实落盘产物的权威清单（per-run manifest）。

不看模型说什么，只看文件系统：任务工作区在这一轮开跑前后做两次 stat 快照，
对比出「本轮新建 / 本轮更新」的文件。清单项是结构化的，不从模型正文里猜文件名。

安全边界（产物可能被任务里的模型 / 脚本写过，按不可信处理）：
  - 只认 task workspace 之内的普通文件；相对路径用 `/`，可含嵌套用户输出目录。
  - 任何一层是 symlink → 排除；realpath 必须仍落在 workspace 真实目录里 → 排除。
  - 绝对路径 / `..` / `.` / 空 → 排除；不做任意宿主路径访问。
  - 隐藏文件/目录（任意一层以 `.` 开头）、sessions、__pycache__、临时内部文件 → 排除。
  - 本轮未新建也未修改（stale / unmodified）→ 排除。
"""
from __future__ import annotations

import os
import re
import secrets
import stat
from typing import Optional

# 不算「用户产物」的目录：会话状态、缓存、版本控制、我们自己的内部东西
SKIP_DIRS = frozenset({
    "sessions", "__pycache__", ".git", ".svn", ".hg",
    ".cache", ".config", "node_modules", ".venv", "venv",
    "dist", "build", "target", ".next",
    ".fa", ".fa_tmp", "__fa_tmp__",
})

# 临时 / 未完成 / 内部后缀：从不当成交付物
TEMP_SUFFIXES = (
    ".tmp", ".temp", ".part", ".partial", ".crdownload", ".download",
    ".swp", ".swx", ".swn", ".swo", ".swm", ".lock", ".lck", ".pid",
    ".pidfile", ".fifo", ".sock", ".bak", ".orig", ".rej",
)

# 临时 / 内部文件名
TEMP_NAMES = frozenset({
    ".DS_Store", "Thumbs.db", "desktop.ini",
})

_TEMP_PREFIXES = ("~$", ".#", ".tmp-", "tmp.", ".goutputstream-")

MARKDOWN_EXTS = (".md", ".markdown")
TEXT_EXTS = (".txt", ".log", ".json", ".csv", ".tsv", ".yaml", ".yml", ".xml", ".html", ".htm", ".css", ".js")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".ico", ".tiff")


def artifact_kind(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    if ext in MARKDOWN_EXTS:
        return "markdown"
    if ext in TEXT_EXTS:
        return "text"
    if ext in IMAGE_EXTS:
        return "image"
    return "file"


def _norm_rel(rel: str) -> str:
    """相对路径归一化：反斜杠→`/`，去掉多余分隔。"""
    return rel.replace(os.sep, "/").replace("\\", "/")


def _component_ok(component: str) -> bool:
    if not component or component in (".", ".."):
        return False
    if component.startswith("."):
        return False            # hidden（含 . / ..）
    if component in SKIP_DIRS:
        return False
    if component in TEMP_NAMES:
        return False
    return True


def _name_ok(name: str) -> bool:
    if name in TEMP_NAMES:
        return False
    low = name.lower()
    for suf in TEMP_SUFFIXES:
        if low.endswith(suf):
            return False
    for pre in _TEMP_PREFIXES:
        if name.startswith(pre):
            return False
    if name.endswith("~") or name.endswith(".~lock"):
        return False
    if low.endswith(".tmp.lock") or ".tmp." in low:
        return False
    return True


def _is_within(root_real: str, target_real: str) -> bool:
    try:
        return os.path.commonpath([root_real, target_real]) == root_real
    except ValueError:
        return False


def safe_relpath(workspace: str, name: str) -> Optional[str]:
    """把客户端给的相对路径解析成 workspace 内的真实文件，返回真实绝对路径；不合法返回 None。

    不做任何任意宿主路径访问：
      - 拒绝空、绝对路径、盘符、`..`、`.`、symlink 任意一层、非普通文件、越界 realpath。
    """
    if not workspace or not name:
        return None
    # 客户端只能给相对路径；去掉可能的前导分隔符/盘符后仍要求不越界
    if name.startswith(("/", "\\")) or (len(name) >= 2 and name[1] == ":"):
        return None
    if os.path.isabs(name):
        return None
    norm = _norm_rel(name).strip("/")
    if not norm or norm.startswith("../") or norm == ".." or "/../" in ("/" + norm + "/"):
        return None
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts:
        return None
    for p in parts:
        if p == "..":
            return None
    if any(part.startswith(".") for part in parts):
        # hidden 文件/目录不作为产物（也不让通过端点访问）
        return None
    if any(part in SKIP_DIRS for part in parts):
        return None

    root = os.path.abspath(workspace)
    if os.path.islink(root):
        return None
    root_real = os.path.realpath(root)
    if not os.path.isdir(root_real):
        return None

    # 逐层检查 symlink，拒绝任意一层是链接
    cur = root_real
    for p in parts:
        cur = os.path.join(cur, p)
        if os.path.islink(cur):
            return None
    # 名字合法性（最后一段是文件名）
    if not _name_ok(parts[-1]):
        return None

    target_real = os.path.realpath(os.path.join(root_real, *parts))
    if not _is_within(root_real, target_real):
        return None
    if os.path.islink(target_real):
        return None
    if not os.path.isfile(target_real):
        return None
    return target_real


def snapshot_workspace(workspace: str) -> dict[str, tuple[int, int]]:
    """对 workspace 递归做 stat 快照：relpath -> (mtime_ns, size)。

    不跟随 symlink；跳过隐藏/内部/临时；只收普通文件；越界 realpath 丢弃。
    """
    out: dict[str, tuple[int, int]] = {}
    if not workspace:
        return out
    root = os.path.abspath(workspace)
    if os.path.islink(root) or not os.path.isdir(root):
        return out
    root_real = os.path.realpath(root)
    for dirpath, dirnames, filenames in os.walk(root_real, followlinks=False):
        # 原地过滤目录：跳过 hidden / 内部目录 / symlink 目录
        dirnames[:] = sorted(
            d for d in dirnames
            if _component_ok(d) and not os.path.islink(os.path.join(dirpath, d))
        )
        for fn in sorted(filenames):
            if not _component_ok(fn) or not _name_ok(fn):
                continue
            full = os.path.join(dirpath, fn)
            if os.path.islink(full):
                continue
            try:
                if not os.path.isfile(full):
                    continue
                st = os.stat(full, follow_symlinks=False)
            except OSError:
                continue
            real = os.path.realpath(full)
            if not _is_within(root_real, real):
                continue
            rel = _norm_rel(os.path.relpath(full, root_real))
            out[rel] = (st.st_mtime_ns, st.st_size)
    return out


def diff_manifest(before: dict[str, tuple[int, int]],
                  after: dict[str, tuple[int, int]],
                  task_id: str,
                  round_no: int) -> list[dict]:
    """对比前后快照，产出本轮 created/updated 的结构化清单。"""
    manifest: list[dict] = []
    for rel in sorted(after):
        prev = before.get(rel)
        cur = after[rel]
        if prev is not None and prev == cur:
            continue                          # stale / unmodified → 排除
        mtime_ns, size = cur
        change = "created" if prev is None else "updated"
        manifest.append({
            "id": f"{task_id}:{rel}",
            "task_id": task_id,
            "round": round_no,
            "name": rel,                       # 相对路径（可含嵌套目录），`/` 分隔
            "path": rel,
            "relative_path": rel,
            "size": size,
            "kind": artifact_kind(rel),
            "change": change,
            "mtime_ns": mtime_ns,
            # 简单 revision identity：mtime + size；前端用它判断要不要重新预览
            "revision": f"{mtime_ns}:{size}",
        })
    return manifest


def version_matches(path, name, manifests, round_no=None, revision=None, *, fd=None):
    """旧版无版本请求保持兼容；指定轮次时以该轮清单为准，不能用新 revision 冒充旧文件。"""
    if round_no is None and not revision:
        return True
    if not path:
        return False
    if round_no is not None:
        if not str(round_no).isdecimal() or len(str(round_no)) > 12:
            return False
        entries = manifests.get(int(round_no), [])
        entry = next((a for a in entries if a.get("name") == name), None)
        if not entry or not entry.get("revision"):
            return False
        if revision and revision != entry["revision"]:
            return False
        revision = entry["revision"]
    try:
        stat = os.stat(path, follow_symlinks=False) if fd is None else os.fstat(fd)
    except OSError:
        return False
    return revision == f"{stat.st_mtime_ns}:{stat.st_size}"


def matches_text_reply(workspace, manifests, round_no, answer):
    """Compare a short worker answer with one recorded file revision. Never return file data."""
    entries = manifests.get(round_no) or []
    if not answer or len(entries) != 1:
        return False
    name = entries[0].get("name")
    path = safe_relpath(workspace, name) if workspace and name else None
    if not path or not entries[0].get("revision"):
        return False
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                return False
            content = os.read(fd, 4097)
            return (len(content) == info.st_size and content.decode("utf-8").strip() == answer
                    and version_matches(path, name, manifests, round_no, fd=fd))
        finally:
            os.close(fd)
    except (OSError, UnicodeError):
        return False


def deliver_markdown(workspace: str, name: str, answer: str) -> None:
    """Publish a complete document in a managed task directory without replacing any entry."""
    if not re.fullmatch(r"[\w-]{1,100}\.md", name, re.I):
        raise ValueError("invalid filename")
    # Some headless clients prefix a short acknowledgement. Only publish a
    # single complete frame, never the acknowledgement or an incomplete body.
    prefix, marker, rest = answer.strip().partition("<!-- FA-DOCUMENT -->")
    if not marker or len(prefix) > 300 or "<!-- FA-" in prefix or "<!-- FA-DOCUMENT -->" in rest:
        raise ValueError("ambiguous or incomplete document")
    match = re.fullmatch(r"<!-- FA-DOCUMENT -->\r?\n(.+?)\r?\n<!-- FA-END -->", marker + rest, re.S)
    if not match or not match[1].strip() or "<!-- FA-END -->" in match[1]:
        raise ValueError("missing or incomplete document")
    folder = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temp = ".fa-" + secrets.token_hex(16)
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(match[1] + "\n")
            os.link(temp, name, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
        finally:
            os.unlink(temp, dir_fd=folder)
    finally:
        os.close(folder)
