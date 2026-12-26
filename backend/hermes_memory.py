"""Hermes-style persistent memory & self-evolving skills engine for Final Agent.

Inspired by NousResearch/hermes-agent:
- Transparent, human-editable Markdown files (no opaque vector DB required):
  - `~/.fa/memory/USER.md`   : user preferences, communication style, routing habits, contacts
  - `~/.fa/memory/MEMORY.md` : cross-session project/environment facts & lessons learned
  - `~/.fa/skills/<slug>/SKILL.md` : self-evolved reusable skills with YAML frontmatter
- Lightweight SQLite FTS5 episodic memory (`~/.fa/memory/episodes.sqlite`) for
  sub-millisecond cross-session keyword recall.
- Background Curator: extracts explicit user preferences & facts from chat turns and
  completed tasks (deterministic fast-path + optional cheap LLM distillation), and
  evolves recurring workflows into reusable SKILL.md entries.
"""
from __future__ import annotations

from contextlib import closing
import datetime as _dt
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

DEFAULT_FA_DIR = Path.home() / ".fa"

DEFAULT_USER_MD = """# 用户画像与偏好（USER.md）

> 在这里手动补充给主 Router 的偏好。自动整理的画像可在「关于我」查看和调整。

## 沟通与交付风格
- 结论先行、简洁直接，用中文回复。
- 涉及对外消息源（本地收件箱 / GitHub / 企业 Git）默认只读，绝不擅自回复群聊或发表评论，需要回复时给出可直接复制的草稿。

## 路由与工程习惯
- 能复用成熟开源方案就不重复造轮子。
- 开发阶段改动验证通过后及时提交代码。
"""

DEFAULT_MEMORY_MD = """# 长期工作记忆（MEMORY.md）

> 跨会话沉淀的项目映射、环境事实与踩坑经验。

## 工作区与项目
- Final Agent 仓库：本地 macOS 桌面助手，主 Router 负责记忆、路由与产物核验，任务可交给用户指定或自动选出的本机 Agent 执行。
"""

_PREF_PATTERNS = [
    re.compile(r"(?:以后|之后|今后|记住|别忘了|默认|一律|每次都|不要再|千万别|绝不要)[^。！？\n]{3,80}"),
    re.compile(r"(?:我喜欢|我习惯|我偏好|我的习惯是|我的风格是)[^。！？\n]{3,80}"),
]

_FACT_PATTERNS = [
    re.compile(r"(?:对应(?:仓库|项目|服务)|仓库在|路径在|地址是|负责人是|群是)[^。！？\n]{3,80}"),
]


def _slugify(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff_-]+", "-", (name or "").strip().lower()).strip("-")
    return s[:48] or f"skill-{int(time.time())}"


def _now_iso() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def _parse_skill_md(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    meta: dict[str, Any] = {
        "slug": path.parent.name,
        "name": path.parent.name,
        "description": "",
        "triggers": [],
        "uses": 0,
        "updatedAt": "",
        "path": str(path),
        "content": raw,
        "body": raw,
    }
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) == 3:
            fm, body = parts[1], parts[2].lstrip("\n")
            meta["body"] = body
            for line in fm.splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                k = k.strip().lower()
                v = v.strip().strip('"').strip("'")
                if k == "name" and v:
                    meta["name"] = v
                elif k == "description":
                    meta["description"] = v
                elif k == "triggers":
                    meta["triggers"] = [x.strip() for x in v.strip("[]").replace("，", ",").split(",") if x.strip()]
                elif k == "uses":
                    try:
                        meta["uses"] = int(v)
                    except ValueError:
                        pass
                elif k in ("updated_at", "updatedat"):
                    meta["updatedAt"] = v
    return meta


def _render_skill_md(
    *,
    name: str,
    description: str,
    triggers: list[str],
    body: str,
    uses: int = 0,
    updated_at: str = "",
) -> str:
    trig_str = ", ".join(t.strip() for t in triggers if t.strip())
    ts = updated_at or _now_iso()
    return (
        f"---\n"
        f"name: {name.strip()}\n"
        f"description: {description.strip()}\n"
        f"triggers: [{trig_str}]\n"
        f"uses: {int(uses)}\n"
        f"updated_at: {ts}\n"
        f"---\n\n"
        f"{body.strip()}\n"
    )


class HermesMemory:
    """Thread-safe Hermes-style memory, FTS5 episodic store, and self-evolving skills manager."""

    def __init__(self, *, base_dir: Optional[Path | str] = None) -> None:
        self._lock = threading.RLock()
        env_dir = os.environ.get("FA_MEMORY_DIR")
        root = Path(base_dir or env_dir or DEFAULT_FA_DIR).expanduser()
        self._mem_dir = root / "memory"
        self._skills_dir = root / "skills"
        self._user_path = self._mem_dir / "USER.md"
        self._memory_path = self._mem_dir / "MEMORY.md"
        self._db_path = self._mem_dir / "episodes.sqlite"

        self._mem_dir.mkdir(parents=True, exist_ok=True)
        self._skills_dir.mkdir(parents=True, exist_ok=True)
        if not self._user_path.exists():
            self._user_path.write_text(DEFAULT_USER_MD, encoding="utf-8")
        if not self._memory_path.exists():
            self._memory_path.write_text(DEFAULT_MEMORY_MD, encoding="utf-8")
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=3.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS episodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT DEFAULT '',
                    runtime TEXT DEFAULT '',
                    verdict TEXT DEFAULT '',
                    user_text TEXT NOT NULL,
                    summary TEXT DEFAULT '',
                    tags TEXT DEFAULT '',
                    created_at REAL NOT NULL
                )
            """)
            try:
                conn.execute("""
                    CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts
                    USING fts5(user_text, summary, tags, content='episodes', content_rowid='id')
                """)
            except sqlite3.OperationalError:
                pass
            conn.commit()

    # ---- Markdown files ----------------------------------------------------
    def read_user_md(self) -> str:
        with self._lock:
            return self._user_path.read_text(encoding="utf-8", errors="replace") if self._user_path.exists() else ""

    def read_memory_md(self) -> str:
        with self._lock:
            return self._memory_path.read_text(encoding="utf-8", errors="replace") if self._memory_path.exists() else ""

    def write_user_md(self, content: str) -> str:
        with self._lock:
            self._user_path.write_text(content or "", encoding="utf-8")
            return self.read_user_md()

    def write_memory_md(self, content: str) -> str:
        with self._lock:
            self._memory_path.write_text(content or "", encoding="utf-8")
            return self.read_memory_md()

    def append_user_preference(self, bullet: str) -> bool:
        clean = bullet.strip().lstrip("-•* ").strip()
        if len(clean) < 4:
            return False
        with self._lock:
            cur = self.read_user_md()
            if clean.lower() in cur.lower():
                return False
            section_header = "## 自动提炼的偏好"
            entry = f"- {clean}  _({_now_iso()})_"
            if section_header in cur:
                new_text = cur.rstrip() + "\n" + entry + "\n"
            else:
                new_text = cur.rstrip() + f"\n\n{section_header}\n{entry}\n"
            self._user_path.write_text(new_text, encoding="utf-8")
            return True

    def append_memory_fact(self, bullet: str) -> bool:
        clean = bullet.strip().lstrip("-•* ").strip()
        if len(clean) < 4:
            return False
        with self._lock:
            cur = self.read_memory_md()
            if clean.lower() in cur.lower():
                return False
            section_header = "## 自动沉淀的事实"
            entry = f"- {clean}  _({_now_iso()})_"
            if section_header in cur:
                new_text = cur.rstrip() + "\n" + entry + "\n"
            else:
                new_text = cur.rstrip() + f"\n\n{section_header}\n{entry}\n"
            self._memory_path.write_text(new_text, encoding="utf-8")
            return True

    # ---- Skills ------------------------------------------------------------
    def list_skills(self) -> list[dict[str, Any]]:
        with self._lock:
            skills: list[dict[str, Any]] = []
            if not self._skills_dir.is_dir():
                return skills
            for d in sorted(self._skills_dir.iterdir()):
                md = d / "SKILL.md"
                if d.is_dir() and md.is_file():
                    try:
                        skills.append(_parse_skill_md(md))
                    except Exception:
                        pass
            skills.sort(key=lambda s: (int(s.get("uses", 0)), str(s.get("updatedAt", ""))), reverse=True)
            return skills

    def upsert_skill(
        self,
        *,
        name: str,
        description: str = "",
        triggers: Optional[list[str]] = None,
        body: str = "",
        slug: str = "",
        increment_uses: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            s = _slugify(slug or name)
            skill_dir = self._skills_dir / s
            skill_dir.mkdir(parents=True, exist_ok=True)
            md_path = skill_dir / "SKILL.md"
            uses = 0
            if md_path.is_file():
                prev = _parse_skill_md(md_path)
                uses = int(prev.get("uses", 0))
                if not description:
                    description = str(prev.get("description", ""))
                if triggers is None:
                    triggers = list(prev.get("triggers", []))
                if not body:
                    body = str(prev.get("body", ""))
            if increment_uses:
                uses += 1
            rendered = _render_skill_md(
                name=name or s,
                description=description or "",
                triggers=triggers or [],
                body=body or "",
                uses=uses,
            )
            md_path.write_text(rendered, encoding="utf-8")
            return _parse_skill_md(md_path)

    def delete_skill(self, slug: str) -> bool:
        s = _slugify(slug)
        with self._lock:
            d = self._skills_dir / s
            md = d / "SKILL.md"
            if md.is_file():
                md.unlink()
                try:
                    d.rmdir()
                except OSError:
                    pass
                return True
            return False

    def match_skills(self, query: str, *, limit: int = 2) -> list[dict[str, Any]]:
        q = (query or "").strip().lower()
        if not q:
            return []
        scored: list[tuple[int, dict[str, Any]]] = []
        for sk in self.list_skills():
            score = 0
            for trig in sk.get("triggers") or []:
                t = trig.lower()
                if t and t in q:
                    score += 3
            nm = str(sk.get("name") or "").lower()
            if nm and nm in q:
                score += 2
            desc = str(sk.get("description") or "").lower()
            for tok in re.findall(r"[a-zA-Z0-9_]{3,}|[\u4e00-\u9fff]{2,}", q):
                if tok in desc:
                    score += 1
            if score > 0:
                scored.append((score, sk))
        scored.sort(key=lambda x: (x[0], int(x[1].get("uses", 0))), reverse=True)
        return [x[1] for x in scored[:limit]]

    # ---- Episodic SQLite FTS5 store ---------------------------------------
    def record_episode(
        self,
        *,
        user_text: str,
        summary: str = "",
        task_id: str = "",
        runtime: str = "",
        verdict: str = "",
        tags: str = "",
    ) -> int:
        ut = (user_text or "").strip()
        if not ut:
            return 0
        now = time.time()
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "INSERT INTO episodes (task_id, runtime, verdict, user_text, summary, tags, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (task_id, runtime, verdict, ut[:1200], (summary or "")[:1200], tags, now),
            )
            rowid = int(cur.lastrowid or 0)
            try:
                conn.execute(
                    "INSERT INTO episodes_fts (rowid, user_text, summary, tags) VALUES (?, ?, ?, ?)",
                    (rowid, ut[:1200], (summary or "")[:1200], tags),
                )
            except sqlite3.OperationalError:
                pass
            conn.commit()
            return rowid

    def search_episodes(self, query: str, *, limit: int = 5) -> list[dict[str, Any]]:
        q = (query or "").strip()
        if not q:
            return self.recent_episodes(limit=limit)
        tokens = re.findall(r"[a-zA-Z0-9_]{2,}|[\u4e00-\u9fff]{2,}", q)
        with self._lock, closing(self._connect()) as conn, conn:
            rows: list[sqlite3.Row] = []
            if tokens:
                fts_q = " OR ".join(f'"{t}"' for t in tokens[:8])
                try:
                    rows = conn.execute(
                        """
                        SELECT e.id, e.task_id, e.runtime, e.verdict, e.user_text, e.summary, e.tags, e.created_at
                        FROM episodes_fts f
                        JOIN episodes e ON e.id = f.rowid
                        WHERE episodes_fts MATCH ?
                        ORDER BY rank, e.created_at DESC
                        LIMIT ?
                        """,
                        (fts_q, int(limit)),
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = []
            if not rows:
                like = f"%{q[:60]}%"
                rows = conn.execute(
                    """
                    SELECT id, task_id, runtime, verdict, user_text, summary, tags, created_at
                    FROM episodes
                    WHERE user_text LIKE ? OR summary LIKE ? OR tags LIKE ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (like, like, like, int(limit)),
                ).fetchall()
            return [dict(r) for r in rows]

    def recent_episodes(self, *, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT id, task_id, runtime, verdict, user_text, summary, tags, created_at FROM episodes ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    def episode_count(self) -> int:
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT COUNT(*) FROM episodes").fetchone()
            return int(row[0] if row else 0)

    # ---- Curator (extract preferences & facts from conversations) ----------
    def curate_from_turn(
        self,
        *,
        user_text: str,
        assistant_text: str = "",
        task_id: str = "",
        runtime: str = "",
        verdict: str = "",
        llm_curate_fn: Optional[Callable[[str, str], dict[str, Any]]] = None,
        extract_preferences: bool = True,
    ) -> dict[str, Any]:
        """Extract preferences / facts / episodes from a conversation turn or completed task."""
        added_prefs: list[str] = []
        added_facts: list[str] = []
        evolved_skills: list[str] = []

        ut = (user_text or "").strip()
        if ut:
            for pat in (_PREF_PATTERNS if extract_preferences else ()):
                for m in pat.finditer(ut):
                    seg = m.group(0).strip()
                    if self.append_user_preference(seg):
                        added_prefs.append(seg)
            for pat in _FACT_PATTERNS:
                for m in pat.finditer(ut):
                    seg = m.group(0).strip()
                    if self.append_memory_fact(seg):
                        added_facts.append(seg)

        if callable(llm_curate_fn) and (len(ut) >= 12 or len(assistant_text or "") >= 40):
            try:
                out = llm_curate_fn(ut, assistant_text or "") or {}
                for p in out.get("user_preferences") or []:
                    if isinstance(p, str) and self.append_user_preference(p):
                        added_prefs.append(p)
                for f in out.get("memory_facts") or []:
                    if isinstance(f, str) and self.append_memory_fact(f):
                        added_facts.append(f)
                sk = out.get("skill")
                if isinstance(sk, dict) and sk.get("name") and sk.get("body"):
                    saved = self.upsert_skill(
                        name=str(sk["name"]),
                        description=str(sk.get("description") or ""),
                        triggers=list(sk.get("triggers") or []),
                        body=str(sk["body"]),
                        increment_uses=True,
                    )
                    evolved_skills.append(saved["slug"])
            except Exception:
                pass

        ep_id = self.record_episode(
            user_text=ut,
            summary=(assistant_text or "")[:600],
            task_id=task_id,
            runtime=runtime,
            verdict=verdict,
        )
        return {
            "episodeId": ep_id,
            "addedPreferences": added_prefs,
            "addedFacts": added_facts,
            "evolvedSkills": evolved_skills,
        }

    # ---- Prompt context assembly (Hermes tiered injection) -----------------
    def build_prompt_context(self, query: str = "", *, max_chars: int = 2400,
                             manual_preferences_only: bool = False,
                             preferences_only: bool = False) -> str:
        """Assemble compact USER.md + MEMORY.md + matched SKILL.md + FTS5 episodes."""
        parts: list[str] = []
        user_md = self.read_user_md().strip()
        if manual_preferences_only:
            # Preserve hand edits. Retired auto-bullets have a generated date
            # suffix and could resurrect a preference removed in About Me.
            manual, marker, legacy = user_md.partition("## 自动提炼的偏好")
            if marker:
                legacy = re.sub(r"(?m)^- .*?  _\(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}\)_\s*$", "", legacy)
                user_md = (manual + legacy).strip()
        if user_md:
            parts.append("【用户偏好 USER.md】\n" + user_md[:900])
        if preferences_only:
            return "\n".join(parts)[:max_chars]
        mem_md = self.read_memory_md().strip()
        if mem_md:
            parts.append("【长期记忆 MEMORY.md】\n" + mem_md[:800])
        if query:
            matched_skills = self.match_skills(query, limit=2)
            for sk in matched_skills:
                parts.append(f"【匹配技能 {sk['name']}】\n{sk['body'][:500]}")
            eps = self.search_episodes(query, limit=2)
            if eps:
                ep_lines = [f"- ({e.get('task_id') or 'chat'}) {e.get('user_text', '')[:90]} -> {e.get('summary', '')[:120]}" for e in eps]
                parts.append("【相关历史经验】\n" + "\n".join(ep_lines))
        joined = "\n\n".join(parts)
        return joined[:max_chars]

    def snapshot(self) -> dict[str, Any]:
        return {
            "userMd": self.read_user_md(),
            "memoryMd": self.read_memory_md(),
            "userPath": str(self._user_path),
            "memoryPath": str(self._memory_path),
            "skillsDir": str(self._skills_dir),
            "skills": self.list_skills(),
            "episodeCount": self.episode_count(),
            "recentEpisodes": self.recent_episodes(limit=12),
        }
