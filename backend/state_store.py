"""Local SQLite persistence for Final Agent tasks, runs, artifacts, triggers, effects, and FTS5 search."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import threading
import time
from pathlib import Path
from typing import Any

from portrait_store import PortraitStore


_TASK_ID_TAIL_RE = re.compile(r"([0-9]{4,})")
_FILTER_TOKEN_RE = re.compile(r"\b(state|status|source|tier|runtime):([^\s]+)", re.IGNORECASE)

_TASK_EXTRA_COLS: list[tuple[str, str]] = [
    ("title", "TEXT NOT NULL DEFAULT ''"),
    ("prompt", "TEXT NOT NULL DEFAULT ''"),
    ("state", "TEXT NOT NULL DEFAULT 'queued'"),
    ("source_type", "TEXT NOT NULL DEFAULT 'manual'"),
    ("source_ref", "TEXT NOT NULL DEFAULT ''"),
    ("runtime", "TEXT NOT NULL DEFAULT 'pi'"),
    ("tier", "TEXT NOT NULL DEFAULT 'auto'"),
    ("model", "TEXT NOT NULL DEFAULT ''"),
    ("round_count", "INTEGER NOT NULL DEFAULT 0"),
    ("summary", "TEXT NOT NULL DEFAULT ''"),
    ("error_message", "TEXT NOT NULL DEFAULT ''"),
    ("started_at", "REAL NOT NULL DEFAULT 0"),
    ("updated_at", "REAL NOT NULL DEFAULT 0"),
    ("created_at", "REAL NOT NULL DEFAULT 0"),
]


def workspace_sequence(output_dir, prefix: str = "task") -> int:
    """Return the highest occupied task-ID sequence under output_dir."""
    highest = 0
    try:
        entries = os.scandir(Path(output_dir).expanduser())
    except (FileNotFoundError, NotADirectoryError):
        return 0
    with entries:
        for entry in entries:
            name = entry.name
            if not name.startswith(prefix + "-"):
                continue
            match = _TASK_ID_TAIL_RE.fullmatch(name[len(prefix) + 1:])
            if match and (entry.is_dir() or entry.is_symlink() or entry.is_file()):
                highest = max(highest, int(match.group(1)))
    return highest


def _task_title(text: str) -> str:
    first = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return first[:80]


def _extract_task_fields(task: dict) -> dict[str, Any]:
    now = time.time()
    text = str(task.get("text") or "")
    title = str(task.get("title") or _task_title(text))
    state = str(task.get("state") or "queued")
    source_type = str(task.get("source_type") or "manual")
    source_ref = str(task.get("source_ref") or "")
    runtime = str(task.get("runtime") or "pi")
    tier = str(task.get("tier") or "auto")
    model = str(task.get("model") or "")
    round_count = int(task.get("round") or 0)
    summary = str(task.get("question") or task.get("result") or task.get("summary") or "")
    error_message = str(task.get("error") or task.get("error_message") or "")
    started_at = float(task.get("started_at") or 0.0)
    updated_at = float(task.get("updated_at") or now)
    created_at = float(task.get("created_at") or started_at or updated_at or now)
    return {
        "id": str(task["id"]),
        "title": title,
        "prompt": text,
        "state": state,
        "source_type": source_type,
        "source_ref": source_ref,
        "runtime": runtime,
        "tier": tier,
        "model": model,
        "round_count": round_count,
        "summary": summary,
        "error_message": error_message,
        "started_at": started_at,
        "updated_at": updated_at,
        "created_at": created_at,
    }


def _collect_artifact_rows(task: dict) -> list[tuple[str, str, int, str, str, str, int, float]]:
    task_id = str(task["id"])
    now = float(task.get("updated_at") or time.time())
    rows: list[tuple[str, str, int, str, str, str, int, float]] = []
    seen: set[str] = set()
    round_artifacts = task.get("round_artifacts")
    if isinstance(round_artifacts, dict):
        for r_key, items in round_artifacts.items():
            try:
                r_num = int(r_key)
            except (TypeError, ValueError):
                r_num = 0
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or item.get("path") or "")
                if not name:
                    continue
                path = str(item.get("path") or item.get("relative_path") or name)
                aid = f"{task_id}:r{r_num}:{path}"
                if aid in seen:
                    continue
                seen.add(aid)
                kind = str(item.get("kind") or "file")
                size = int(item.get("size") or item.get("size_bytes") or 0)
                rows.append((aid, task_id, r_num, name, path, kind, size, now))
    return rows


def _fts_quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


class StateStore:
    def __init__(self, path: str | Path) -> None:
        path = Path(path).expanduser()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f"State database must be a regular file: {path}")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)

        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._fts_enabled = False
        self._fts_trigram = False
        try:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._init_schema()
            self.portrait = PortraitStore(self._db, self._lock)
        except BaseException:
            self._db.close()
            raise

    def append_worker_stream(self, task_id: str, round_no: int, chunk: str) -> None:
        """Public adapter output only. Keep it out of Router history and task polling."""
        with self._lock, self._db:
            self._db.execute("INSERT INTO worker_stream(task_id,round_no,body) VALUES(?,?,?)",
                             (task_id, round_no, chunk))

    def worker_stream(self, task_id: str, round_no: int) -> str:
        with self._lock:
            return "".join(row[0] for row in self._db.execute(
                "SELECT body FROM worker_stream WHERE task_id=? AND round_no=? ORDER BY seq",
                (task_id, round_no)))

    def runtime_bindings(self) -> dict[tuple[str, str], str]:
        with self._lock:
            rows = self._db.execute("SELECT fa_session,runtime,native_id FROM runtime_sessions")
            return {(sid, runtime): native for sid, runtime, native in rows}

    def get_runtime_session(self, fa_session: str, runtime: str) -> str:
        with self._lock:
            row = self._db.execute(
                "SELECT native_id FROM runtime_sessions WHERE fa_session=? AND runtime=?",
                (fa_session, runtime),
            ).fetchone()
            return row[0] if row else ""

    def bind_runtime_session(self, fa_session: str, runtime: str, native_id: str) -> None:
        with self._lock, self._db:
            self._bind_locked(fa_session, runtime, native_id)

    def _bind_locked(self, fa_session: str, runtime: str, native_id: str) -> None:
        if not fa_session or not runtime or not native_id:
            raise ValueError("会话标识不能为空")
        matches = self._db.execute(
            "SELECT fa_session,native_id FROM runtime_sessions WHERE runtime=? "
            "AND (fa_session=? OR native_id=?)", (runtime, fa_session, native_id)
        ).fetchall()
        if any(tuple(row) != (fa_session, native_id) for row in matches):
            raise ValueError("执行会话已绑定，不能覆盖或串用")
        if not matches:
            self._db.execute(
                "INSERT INTO runtime_sessions(fa_session,runtime,native_id) VALUES(?,?,?)",
                (fa_session, runtime, native_id),
            )

    def _init_schema(self) -> None:
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT NOT NULL UNIQUE,
                payload TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                prompt TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'queued',
                source_type TEXT NOT NULL DEFAULT 'manual',
                source_ref TEXT NOT NULL DEFAULT '',
                runtime TEXT NOT NULL DEFAULT 'pi',
                tier TEXT NOT NULL DEFAULT 'auto',
                model TEXT NOT NULL DEFAULT '',
                round_count INTEGER NOT NULL DEFAULT 0,
                summary TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                started_at REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS task_runs (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                round INTEGER NOT NULL,
                instruction TEXT NOT NULL DEFAULT '',
                runtime TEXT NOT NULL DEFAULT 'pi',
                tier TEXT NOT NULL DEFAULT 'auto',
                model TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'queued',
                summary TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                exit_code INTEGER,
                started_at REAL NOT NULL DEFAULT 0,
                finished_at REAL NOT NULL DEFAULT 0,
                UNIQUE(task_id, round)
            );
            CREATE TABLE IF NOT EXISTS task_artifacts (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                run_round INTEGER NOT NULL DEFAULT 0,
                name TEXT NOT NULL,
                path TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'file',
                size_bytes INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS triggers (
                id TEXT PRIMARY KEY,
                source_type TEXT NOT NULL,
                source_name TEXT NOT NULL DEFAULT '',
                external_id TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                task_id TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS effects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                key TEXT NOT NULL,
                payload TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                next_run_at REAL NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0,
                UNIQUE(kind, key)
            );
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY,
                payload TEXT NOT NULL,
                task_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS worker_stream (
                seq INTEGER PRIMARY KEY,
                task_id TEXT NOT NULL,
                round_no INTEGER NOT NULL,
                body TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS worker_stream_order ON worker_stream(task_id, round_no, seq);
            CREATE TABLE IF NOT EXISTS runtime_sessions (
                fa_session TEXT NOT NULL,
                runtime TEXT NOT NULL,
                native_id TEXT NOT NULL,
                PRIMARY KEY (fa_session, runtime)
            );

            CREATE TABLE IF NOT EXISTS prompt_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                revision INTEGER NOT NULL,
                prompt_values TEXT NOT NULL
            );
        """)
        self._migrate_existing_tables()
        self._db.executescript("""
            CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state);
            CREATE INDEX IF NOT EXISTS idx_tasks_source_type ON tasks(source_type);
            CREATE INDEX IF NOT EXISTS idx_tasks_tier ON tasks(tier);
            CREATE INDEX IF NOT EXISTS idx_tasks_updated_at ON tasks(updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_task_runs_task_id ON task_runs(task_id, round);
            CREATE INDEX IF NOT EXISTS idx_task_artifacts_task_id ON task_artifacts(task_id, run_round);
            CREATE INDEX IF NOT EXISTS idx_triggers_status ON triggers(status, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_effects_due ON effects(status, next_run_at, id);
            CREATE INDEX IF NOT EXISTS idx_events_task_id ON events(task_id, seq);
        """)
        self._init_fts()
        self._backfill_structured_tasks()

    def _migrate_existing_tables(self) -> None:
        task_cols = {row[1] for row in self._db.execute("PRAGMA table_info(tasks)").fetchall()}
        for col, col_def in _TASK_EXTRA_COLS:
            if col not in task_cols:
                self._db.execute(f"ALTER TABLE tasks ADD COLUMN {col} {col_def}")
        event_cols = {row[1] for row in self._db.execute("PRAGMA table_info(events)").fetchall()}
        if "task_id" not in event_cols:
            self._db.execute("ALTER TABLE events ADD COLUMN task_id TEXT NOT NULL DEFAULT ''")

    def _init_fts(self) -> None:
        try:
            self._db.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS tasks_fts USING fts5("
                "task_id UNINDEXED, title, prompt, summary, error_message, artifacts, "
                "tokenize='trigram')"
            )
            self._fts_enabled = True
            self._fts_trigram = True
        except sqlite3.OperationalError:
            try:
                self._db.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS tasks_fts USING fts5("
                    "task_id UNINDEXED, title, prompt, summary, error_message, artifacts)"
                )
                self._fts_enabled = True
                self._fts_trigram = False
            except sqlite3.OperationalError:
                self._fts_enabled = False
                self._fts_trigram = False

    def _backfill_structured_tasks(self) -> None:
        rows = self._db.execute(
            "SELECT id, payload, title FROM tasks WHERE title = ''"
        ).fetchall()
        if not rows:
            return
        with self._db:
            for row in rows:
                try:
                    task = json.loads(row["payload"])
                except (TypeError, ValueError):
                    continue
                if isinstance(task, dict) and task.get("id"):
                    self._upsert_task_locked(task)

    def _upsert_task_locked(self, task: dict) -> None:
        payload = json.dumps(task, ensure_ascii=False)
        f = _extract_task_fields(task)
        self._db.execute(
            """
            INSERT INTO tasks (
                id, payload, title, prompt, state, source_type, source_ref,
                runtime, tier, model, round_count, summary, error_message,
                started_at, updated_at, created_at
            ) VALUES (
                :id, :payload, :title, :prompt, :state, :source_type, :source_ref,
                :runtime, :tier, :model, :round_count, :summary, :error_message,
                :started_at, :updated_at, :created_at
            )
            ON CONFLICT(id) DO UPDATE SET
                payload = excluded.payload,
                title = excluded.title,
                prompt = excluded.prompt,
                state = excluded.state,
                source_type = excluded.source_type,
                source_ref = excluded.source_ref,
                runtime = excluded.runtime,
                tier = excluded.tier,
                model = excluded.model,
                round_count = excluded.round_count,
                summary = excluded.summary,
                error_message = excluded.error_message,
                started_at = CASE WHEN excluded.started_at > 0 THEN excluded.started_at ELSE tasks.started_at END,
                updated_at = excluded.updated_at
            """,
            {**f, "payload": payload},
        )
        # Sync current round into task_runs (immutable per round, updated in-place for the active round)
        reports = task.get("round_reports", {})
        report = reports.get(f["round_count"], reports.get(str(f["round_count"]), {}))
        instruction = report.get("request") or f["prompt"]
        run_summary = (report.get("question") or report.get("output", "")) if report else (
            "" if f["round_count"] and f["state"] == "running" else f["summary"])
        run_id = f"{f['id']}:r{f['round_count']}"
        finished_at = f["updated_at"] if f["state"] in ("completed", "done", "failed", "stopped", "cancelled", "interrupted") else 0.0
        exit_code = 0 if f["state"] in ("completed", "done") else (1 if f["state"] == "failed" else None)
        self._db.execute(
            """
            INSERT INTO task_runs (
                id, task_id, round, instruction, runtime, tier, model,
                state, summary, error_message, exit_code, started_at, finished_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id, round) DO UPDATE SET
                runtime = CASE WHEN task_runs.state IN ('completed', 'done', 'failed', 'stopped') THEN task_runs.runtime ELSE excluded.runtime END,
                tier = excluded.tier,
                model = excluded.model,
                instruction = excluded.instruction,
                state = excluded.state,
                summary = CASE WHEN excluded.summary != '' THEN excluded.summary ELSE task_runs.summary END,
                error_message = excluded.error_message,
                exit_code = CASE WHEN excluded.state = 'waiting' THEN NULL ELSE COALESCE(excluded.exit_code, task_runs.exit_code) END,
                started_at = CASE WHEN task_runs.started_at > 0 THEN task_runs.started_at ELSE excluded.started_at END,
                finished_at = CASE WHEN excluded.finished_at > 0 THEN excluded.finished_at ELSE task_runs.finished_at END
            WHERE NOT (task_runs.state IN ('completed', 'done', 'failed', 'stopped', 'waiting')
                       AND excluded.state IN ('running', 'interrupted'))
            """,
            (
                run_id, f["id"], f["round_count"], instruction,
                f["runtime"], f["tier"], f["model"], f["state"],
                run_summary, f["error_message"], exit_code,
                f["started_at"] or f["updated_at"], finished_at,
            ),
        )
        # Sync artifacts for this task
        art_rows = _collect_artifact_rows(task)
        if art_rows:
            self._db.executemany(
                """
                INSERT INTO task_artifacts (
                    id, task_id, run_round, name, path, kind, size_bytes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    path = excluded.path,
                    kind = excluded.kind,
                    size_bytes = excluded.size_bytes
                """,
                art_rows,
            )
        if self._fts_enabled:
            art_names = " ".join(
                r[0] for r in self._db.execute(
                    "SELECT name FROM task_artifacts WHERE task_id = ? ORDER BY run_round, name",
                    (f["id"],),
                ).fetchall()
            )
            self._db.execute("DELETE FROM tasks_fts WHERE task_id = ?", (f["id"],))
            self._db.execute(
                "INSERT INTO tasks_fts (task_id, title, prompt, summary, error_message, artifacts) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (f["id"], f["title"], f["prompt"], f["summary"], f["error_message"], art_names),
            )

    # ---- Tasks --------------------------------------------------------------

    def load_tasks(self) -> list[dict]:
        return self._load("SELECT payload FROM tasks ORDER BY rowid")

    def save_task(self, task: dict) -> None:
        with self._lock, self._db:
            self._upsert_task_locked(task)
            if task.get("external"):
                self._bind_locked(task["session_id"], task["runtime"], task["external"]["native_id"])

    def load_task_runs(self, task_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, task_id, round, instruction, runtime, tier, model, "
                "state, summary, error_message, exit_code, started_at, finished_at "
                "FROM task_runs WHERE task_id = ? ORDER BY round ASC",
                (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def load_task_artifacts(self, task_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, task_id, run_round, name, path, kind, size_bytes, created_at "
                "FROM task_artifacts WHERE task_id = ? ORDER BY run_round ASC, name ASC",
                (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def search_tasks(
        self,
        query: str = "",
        *,
        state: str = "",
        source: str = "",
        tier: str = "",
        runtime: str = "",
        limit: int = 50,
    ) -> list[dict]:
        """SQL + FTS5 search over tasks & artifacts.

        Supports inline structured tokens like `state:failed`, `source:local_inbox`,
        `tier:pro`, `runtime:pi` mixed with free-text Chinese/English terms.
        """
        raw = (query or "").strip()
        filters = {
            "state": (state or "").strip().lower(),
            "source": (source or "").strip().lower(),
            "tier": (tier or "").strip().lower(),
            "runtime": (runtime or "").strip().lower(),
        }

        def _consume(match: re.Match) -> str:
            k = match.group(1).lower()
            v = match.group(2).strip().lower()
            if k == "status":
                k = "state"
            if k in filters and not filters[k]:
                filters[k] = v
            return " "

        free_text = _FILTER_TOKEN_RE.sub(_consume, raw).strip()
        where: list[str] = []
        params: list[Any] = []

        if filters["state"]:
            st = filters["state"]
            if st == "done":
                where.append("t.state IN ('completed', 'done')")
            else:
                where.append("LOWER(t.state) = ?")
                params.append(st)
        if filters["source"]:
            where.append("LOWER(t.source_type) = ?")
            params.append(filters["source"])
        if filters["tier"]:
            where.append("LOWER(t.tier) = ?")
            params.append(filters["tier"])
        if filters["runtime"]:
            where.append("LOWER(t.runtime) = ?")
            params.append(filters["runtime"])

        if free_text:
            terms = [tok for tok in free_text.split() if tok]
            for term in terms:
                use_fts = self._fts_enabled and (not self._fts_trigram or len(term) >= 3)
                if use_fts:
                    where.append(
                        "t.id IN (SELECT task_id FROM tasks_fts WHERE tasks_fts MATCH ?)"
                    )
                    params.append(_fts_quote(term))
                else:
                    like = f"%{term}%"
                    where.append(
                        "(t.title LIKE ? OR t.prompt LIKE ? OR t.summary LIKE ? "
                        "OR t.error_message LIKE ? OR t.id LIKE ? "
                        "OR EXISTS (SELECT 1 FROM task_artifacts a WHERE a.task_id = t.id AND a.name LIKE ?))"
                    )
                    params.extend([like, like, like, like, like, like])

        sql = (
            "SELECT t.id, t.title, t.prompt, t.state, t.source_type, t.source_ref, "
            "t.runtime, t.tier, t.model, t.round_count, t.summary, t.error_message, "
            "t.started_at, t.updated_at, t.created_at, t.payload "
            "FROM tasks t "
        )
        if where:
            sql += "WHERE " + " AND ".join(where) + " "
        sql += "ORDER BY t.updated_at DESC, t.rowid DESC LIMIT ?"
        params.append(max(1, min(int(limit or 50), 200)))

        with self._lock:
            rows = self._db.execute(sql, params).fetchall()
            out: list[dict] = []
            for r in rows:
                arts = [
                    dict(a) for a in self._db.execute(
                        "SELECT id, task_id, run_round, name, path, kind, size_bytes "
                        "FROM task_artifacts WHERE task_id = ? ORDER BY run_round DESC, name ASC",
                        (r["id"],),
                    ).fetchall()
                ]
                out.append({
                    "id": r["id"],
                    "title": r["title"],
                    "text": r["prompt"],
                    "state": r["state"],
                    "source_type": r["source_type"],
                    "source_ref": r["source_ref"],
                    "runtime": r["runtime"],
                    "tier": r["tier"],
                    "model": r["model"],
                    "round": r["round_count"],
                    "result": r["summary"],
                    "question": r["summary"] if r["state"] == "waiting" else "",
                    "error": r["error_message"],
                    "started_at": r["started_at"],
                    "updated_at": r["updated_at"],
                    "created_at": r["created_at"],
                    "artifacts": arts,
                })
        return out

    # ---- Triggers (Acceptance-First Inbox) ----------------------------------

    def save_trigger(self, trigger: dict) -> dict:
        now = time.time()
        tid = str(trigger["id"])
        row = {
            "id": tid,
            "source_type": str(trigger.get("source_type") or "manual"),
            "source_name": str(trigger.get("source_name") or ""),
            "external_id": str(trigger.get("external_id") or ""),
            "content": str(trigger.get("content") or ""),
            "status": str(trigger.get("status") or "pending"),
            "task_id": str(trigger.get("task_id") or ""),
            "created_at": float(trigger.get("created_at") or now),
            "updated_at": float(trigger.get("updated_at") or now),
        }
        with self._lock, self._db:
            self._db.execute(
                """
                INSERT INTO triggers (
                    id, source_type, source_name, external_id, content,
                    status, task_id, created_at, updated_at
                ) VALUES (
                    :id, :source_type, :source_name, :external_id, :content,
                    :status, :task_id, :created_at, :updated_at
                )
                ON CONFLICT(id) DO UPDATE SET
                    source_name = excluded.source_name,
                    content = excluded.content,
                    status = excluded.status,
                    task_id = CASE WHEN excluded.task_id != '' THEN excluded.task_id ELSE triggers.task_id END,
                    updated_at = excluded.updated_at
                """,
                row,
            )
        return row

    def list_triggers(self, status: str = "") -> list[dict]:
        sql = (
            "SELECT id, source_type, source_name, external_id, content, "
            "status, task_id, created_at, updated_at FROM triggers "
        )
        params: list[Any] = []
        if status:
            sql += "WHERE status = ? "
            params.append(status)
        sql += "ORDER BY created_at DESC"
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, params).fetchall()]

    def update_trigger_status(self, trigger_id: str, status: str, task_id: str = "") -> bool:
        now = time.time()
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE triggers SET status = ?, task_id = CASE WHEN ? != '' THEN ? ELSE task_id END, "
                "updated_at = ? WHERE id = ?",
                (status, task_id, task_id, now, trigger_id),
            )
            return cur.rowcount > 0

    # ---- Persistent Effects Outbox Queue ------------------------------------

    def enqueue_effect(self, kind: str, key: str, payload: dict, delay_sec: float = 0.0) -> int:
        """Persist an effect with dsh-style kind/key coalescing."""
        now = time.time()
        due = now + max(0.0, float(delay_sec))
        raw = json.dumps(payload, ensure_ascii=False)
        with self._lock, self._db:
            cur = self._db.execute(
                """
                INSERT INTO effects (kind, key, payload, status, attempts, next_run_at, last_error, created_at, updated_at)
                VALUES (?, ?, ?, 'pending', 0, ?, '', ?, ?)
                ON CONFLICT(kind, key) DO UPDATE SET
                    payload = excluded.payload,
                    status = 'pending',
                    attempts = 0,
                    next_run_at = excluded.next_run_at,
                    last_error = '',
                    updated_at = excluded.updated_at
                """,
                (kind, key, raw, due, now, now),
            )
            row = self._db.execute(
                "SELECT id FROM effects WHERE kind = ? AND key = ?", (kind, key)
            ).fetchone()
            return int(row["id"]) if row else int(cur.lastrowid or 0)

    def claim_due_effect(self, now: float | None = None) -> dict | None:
        """Atomically claim the oldest due pending effect."""
        ts = time.time() if now is None else float(now)
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT id, kind, key, payload, attempts FROM effects "
                "WHERE status = 'pending' AND next_run_at <= ? "
                "ORDER BY next_run_at ASC, id ASC LIMIT 1",
                (ts,),
            ).fetchone()
            if row is None:
                return None
            self._db.execute(
                "UPDATE effects SET status = 'running', attempts = attempts + 1, updated_at = ? WHERE id = ?",
                (ts, row["id"]),
            )
            return {
                "id": int(row["id"]),
                "kind": str(row["kind"]),
                "key": str(row["key"]),
                "payload": json.loads(row["payload"]),
                "attempts": int(row["attempts"]) + 1,
            }

    def complete_effect(self, effect_id: int) -> None:
        now = time.time()
        with self._lock, self._db:
            self._db.execute(
                "UPDATE effects SET status = 'done', last_error = '', updated_at = ? WHERE id = ?",
                (now, effect_id),
            )

    def fail_effect(
        self,
        effect_id: int,
        error: str,
        *,
        attempts: int = 1,
        max_attempts: int = 3,
        base_backoff_sec: float = 1.5,
    ) -> str:
        now = time.time()
        if attempts < max_attempts:
            next_at = now + base_backoff_sec * (2 ** max(0, attempts - 1))
            status = "pending"
        else:
            next_at = now
            status = "failed"
        with self._lock, self._db:
            self._db.execute(
                "UPDATE effects SET status = ?, next_run_at = ?, last_error = ?, updated_at = ? WHERE id = ?",
                (status, next_at, str(error)[:500], now, effect_id),
            )
        return status

    def recover_stale_effects(self) -> int:
        """On restart, mark any in-flight 'running' effects as failed so they don't stay stuck."""
        now = time.time()
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE effects SET status = 'failed', last_error = 'interrupted by restart', updated_at = ? "
                "WHERE status = 'running'",
                (now,),
            )
            return cur.rowcount

    def pending_effect_count(self) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) AS cnt FROM effects WHERE status IN ('pending', 'running')"
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def list_effects(self, status: str = "") -> list[dict]:
        sql = "SELECT id, kind, key, payload, status, attempts, next_run_at, last_error, created_at, updated_at FROM effects "
        params: list[Any] = []
        if status:
            sql += "WHERE status = ? "
            params.append(status)
        sql += "ORDER BY id DESC LIMIT 100"
        with self._lock:
            rows = self._db.execute(sql, params).fetchall()
        out: list[dict] = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d["payload"])
            except (TypeError, ValueError):
                pass
            out.append(d)
        return out

    # ---- Events -------------------------------------------------------------

    def load_events(self, task_id: str = "") -> list[dict]:
        if task_id:
            return self._load("SELECT payload FROM events WHERE task_id = ? ORDER BY seq", (task_id,))
        return self._load("SELECT payload FROM events ORDER BY seq")

    def save_event(self, event: dict) -> None:
        payload = json.dumps(event, ensure_ascii=False)
        task_id = str(event.get("task_id") or "")
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO events (seq, payload, task_id) VALUES (?, ?, ?)",
                (event["seq"], payload, task_id),
            )

    # ---- Prompt Settings ----------------------------------------------------

    def load_prompts(self):
        """Current prompt override row as (revision, values) or None."""
        with self._lock:
            row = self._db.execute(
                "SELECT revision, prompt_values FROM prompt_settings WHERE id = 1"
            ).fetchone()
        if row is None:
            return None
        return row[0], json.loads(row[1])

    def save_prompts(self, revision: int, values: dict) -> None:
        """Atomically persist the single canonical prompt override row."""
        payload = json.dumps(values, ensure_ascii=False)
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO prompt_settings (id, revision, prompt_values) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET revision = excluded.revision, "
                "prompt_values = excluded.prompt_values",
                (revision, payload),
            )

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _load(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            rows = self._db.execute(sql, params).fetchall()
        return [json.loads(payload) for (payload,) in rows]
