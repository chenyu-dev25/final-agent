"""Answer explicit desktop location questions with file names, never file contents."""
from __future__ import annotations

from itertools import groupby
import re
import subprocess
from pathlib import Path

# Keep compound tasks (e.g. locate and edit) and generic questions on the normal route.
_NAME = r'(?P<name>[a-z0-9][a-z0-9_.+-]{1,79}|[「“"`][\w .+-]{2,80}[」”"`])'
_MACHINE = r"(?:在)?(?:我的?)?(?:电脑|本机|本地|机器|mac)(?:里面|上面|上|里)?"
_QUERY = re.compile(
    r"(?:请)?(?:帮我|你)?\s*(?P<machine>" + _MACHINE + r")?\s*"
    r"(?P<find>(?:帮我|你)?(?:找一下|找找|找下|查找|搜一下|找|搜))?\s*"
    r"(?P<scope>" + _MACHINE + r")?\s*(?:的|有个|有一个|有没有)?\s*"
    + _NAME + r"\s*(?P<kind>(?:这个|的)?(?:项目|仓库|源码|程序|应用|文件夹|目录|路径))?"
    r"\s*(?P<ask>(?:[，, ]*(?:你|帮我)?(?:找一下|找找|找下|能找到吗|在哪(?:里|儿)?|放在哪(?:里|儿)?|有吗|吗))+)?"
    r"[？?。！!\s]*", re.I)
_PATH = re.compile(r"(?:请)?(?:把路径(?:发|给)我|(?:给我|发我|只要|只给我)?(?:完整|绝对|项目|源码)?路径(?:呢|给我)?)"
                   r"(?:[，, ]+我(?:在|用)\s*(?:[a-z][a-z0-9 -]{0,24}|访达|编辑器)\s*(?:里面|里)?打开)?[？?。！!\s]*", re.I)


def subject(text):
    if len(text) > 200:
        return ""
    m = _QUERY.fullmatch(text.strip())
    if not m or not (m["find"] or m["ask"] or "有没有" in text):
        return ""
    if not (m["machine"] or m["scope"] or (m["kind"] and re.search(r"路径|目录|文件夹|在哪", text))):
        return ""
    name = m['name'].strip('「」“”"` ')
    return name if len(name) >= 2 and name[0].isalnum() else ""


def asks_path(text):
    return bool(_PATH.fullmatch(text.strip()))


def _spotlight(name, roots):
    # subject() allows neither Spotlight metacharacters nor path components.
    cmd = ["/usr/bin/mdfind", "-0"]
    for root in roots:
        cmd.extend(("-onlyin", str(root)))
    cmd.append(f'kMDItemFSName == "{name}*"cd')
    try:
        found = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               timeout=3, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [Path(p.decode(errors="replace")) for p in found.split(b"\0") if p]


def locate(name, workspaces):
    if not re.fullmatch(r"[\w][\w .+-]{1,79}", name):
        return []
    home = Path.home()
    roots = [home / d for d in ("Documents", "Downloads", "Desktop", "Applications")] + [Path("/Applications")]
    roots = [p for p in roots if p.is_dir() and not p.is_symlink()]
    if not roots:
        return []
    pattern = re.compile(re.escape(name) + r"(?:[-_ ]v?\d+(?:\.\d+)*)?(?:\.app|\.zip|\.tar\.gz|\.dmg)?", re.I)
    paths = set(_spotlight(name, roots))
    paths.update(Path(w["path"]) for w in workspaces())
    # Still handle newly downloaded archives and top-level folders before indexing.
    for root in roots:
        try:
            paths.update(root.iterdir())
        except OSError:
            pass
    hits = {}
    for path in paths:
        if not pattern.fullmatch(path.name) or not str(path).isprintable() or "`" in str(path):
            continue
        parts = next((path.relative_to(root).parts for root in roots if path.is_relative_to(root)), ())
        if not parts or any(part.startswith(".") or part in ("node_modules", "__pycache__") for part in parts):
            continue
        try:
            if path.resolve(strict=True) != path:
                continue
            if path.is_dir():
                kind = "应用" if path.suffix.lower() == ".app" else "目录"
                if kind == "目录" and any((path / f).exists() for f in
                                        (".git", "pyproject.toml", "package.json", "go.mod", "Cargo.toml", "pom.xml")):
                    kind = "项目"
            elif path.is_file():
                kind = "压缩包" if path.name.lower().endswith((".tar.gz", ".zip")) else "文件"
            else:
                continue
            hits[path] = kind
        except (OSError, RuntimeError):
            continue
    priority = ("项目", "目录", "应用", "压缩包", "文件")
    ordered = sorted(hits, key=lambda p: (priority.index(hits[p]), len(p.parts), str(p)))
    return [(hits[p], p) for p in ordered if not any(a in hits for a in p.parents)]


def answer(name, hits, paths_only=False):
    if not hits:
        return f"在本机的文稿、下载、桌面和应用程序目录中没找到与「{name}」同名的项目或文件。未被索引的子目录可能有遗漏。"
    if paths_only:
        options = [p for kind, p in hits if kind == hits[0][0]]
        if len(options) == 1:
            return f"`{options[0]}`"
        intro = f"有 {len(options)} 个同名{hits[0][0]}，" + ("路径如下。" if len(options) <= 5 else "先列出 5 个。")
        return intro + "\n\n" + "\n\n".join(f"`{p}`" for p in options[:5])
    intro = f"在本机找到了「{name}」。" if len(hits) <= 5 else f"本机有 {len(hits)} 处匹配「{name}」，先列出 5 处。"
    sections = [intro]
    for kind, group in groupby(hits[:5], key=lambda item: item[0]):
        label = "项目目录" if kind == "项目" else kind
        sections.append(f"**{label}**\n\n" + "\n\n".join(f"`{path}`" for _, path in group))
    return "\n\n".join(sections)
