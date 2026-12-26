"""Opt-in first build of the local routing preview index. No downloads or refresh."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import uuid
import zlib

import agent_sessions
import preview_search as search
import preview_sources

_BUILD_PROFILE = ('(version 1)(allow default)(deny network*)(deny file-write*)'
                  '(allow file-write* (subpath (param "ROOT")))')


def _install(base, source):
    folder = base / "bin"
    folder.mkdir(mode=0o700, exist_ok=True)
    binary = folder / "memex"
    if folder.is_symlink() or binary.is_symlink():
        raise ValueError()
    if binary.exists():
        if hashlib.sha256(binary.read_bytes()).hexdigest() != search._BINARY_HASH:
            raise ValueError()
        return binary
    blob = source.expanduser().read_bytes()
    if hashlib.sha256(blob).hexdigest() != search._BINARY_HASH:
        raise ValueError()
    with binary.open("xb") as out:
        out.write(blob)
    binary.chmod(0o700)
    return binary


def _collect():
    sessions = {}
    sources = preview_sources.discover(Path.home(), Path(agent_sessions.adapters.out_base()))
    for source in sources:
        item = preview_sources.read(source)
        if not item or item.subagent:
            continue
        turns = sessions.setdefault((item.agent, item.sid), set())
        for stamp, (role, text) in zip(item.timestamps, item.messages):
            turns.add((stamp or item.updated, role, text))
    return sessions


def _prepare(root, sessions):
    salt, library = os.urandom(16), {}
    for (agent, sid), turns in sessions.items():
        doc = str(uuid.uuid4())
        folder = root / ".claude/projects" / agent
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        indexed = []
        with (folder / (doc + ".jsonl")).open("x") as out:
            for stamp, role, text in sorted(turns):
                content = search._encode(search._terms(text), salt)
                if not content:
                    continue
                row = dict(sessionId=doc, uuid=str(uuid.uuid4()), type=role, cwd="/fa/" + agent,
                           timestamp=datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                           message=dict(role=role, content=content))
                out.write(json.dumps(row, separators=(",", ":")) + "\n")
                indexed.append([stamp, role, text])
        if indexed:
            library[doc] = [agent, sid, indexed]
    if not library:
        raise ValueError()
    # This private map contains filtered excerpts, not ciphertext. Only the
    # pseudonymous projection goes to Memex. No excerpts are printed.
    payload = json.dumps([salt.hex(), library], ensure_ascii=False, separators=(",", ":"))
    (root / "library.bin").write_bytes(zlib.compress(payload.encode(), 3))
    return salt, library


def build(source: Path) -> int:
    base = search._BASE
    base.mkdir(parents=True, mode=0o700, exist_ok=True)
    pointer = base / "CURRENT"
    if (base.resolve() != base or base.stat().st_uid != os.getuid() or base.stat().st_mode & 0o077
            or pointer.exists() or pointer.is_symlink()):
        raise ValueError()
    binary = _install(base, source)
    root = base / ("gen-" + uuid.uuid4().hex)
    root.mkdir(mode=0o700)
    try:
        (root / ".memex").mkdir(mode=0o700)
        (root / ".memex/config.toml").write_bytes(search._CONFIG)
        salt, library = _prepare(root, _collect())
        command = ["/usr/bin/sandbox-exec", "-D", "ROOT=" + str(root), "-p", _BUILD_PROFILE,
                   str(binary), "--non-interactive", "--no-update-check", "index",
                   "--only-source", "claude", "--no-embeddings", "--claude-path",
                   str(root / ".claude/projects"), "--root", str(root / ".memex")]
        subprocess.run(command, cwd=root, env=search._env(root), stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300, check=True)
        shutil.rmtree(root / ".claude")
        probe = next(iter(library.values()))[2][0][2]
        if not search._lookup((binary, root, salt, library), search._terms(probe), time.monotonic() + 5):
            raise ValueError()
        # Publish only after a successful read. Hard-link creation refuses to
        # overwrite a prior generation, even with two concurrent CLI processes.
        ready = root / "READY"
        ready.write_text(root.name, "ascii")
        os.link(ready, pointer)
        return len(library)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise


def main():
    cli = argparse.ArgumentParser(description="首次构建 FA 本机会话检索索引，仅读取本机未压缩的会话。")
    cli.add_argument("--build", action="store_true", required=True)
    cli.add_argument("--memex", type=Path, required=True, help="本机 Memex 0.42.0 macOS 可执行文件")
    args = cli.parse_args()
    os.umask(0o077)
    try:
        count = build(args.memex)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError, KeyError, OverflowError):
        cli.exit(1, "未建立索引。请检查是否已有索引、Memex 版本、本机会话及私有目录权限。\n")
    print(f"已在本机建立 {count} 段会话的索引。")


if __name__ == "__main__":
    main()
