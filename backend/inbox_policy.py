"""Opt-in policy for dispatching narrowly scoped, read-only LocalInbox candidates."""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

_PERIOD = r"(今天上午|今天下午|今天晚上|今天|昨天下午|昨天|前天|上午|下午|今晚)"
_BRANCH_REQUESTS = (
    re.compile(rf"/查分支[ \t]+{_PERIOD}"),
    re.compile(rf"(?:请)?(?:帮我)?(?:查一下|查找|查|找一下|找|看一下|查看)(?:我)?{_PERIOD}(?:的)?(?:那个)?分支[。？?]?"),
    re.compile(rf"{_PERIOD}(?:的)?(?:那个)?分支(?:在哪里|在哪儿|在哪|在哪看)[。？?]?"),
)
_PERIOD_ALIASES = {"上午": "今天上午", "下午": "今天下午", "今晚": "今天晚上"}
_WORKER_EXPIRY_SECONDS = 900
_MAX_FUTURE_SECONDS = 300


def _canonical_query(candidate: dict[str, Any]) -> str | None:
    """Match an entire single-message request and emit only fixed vocabulary."""
    text = candidate.get("text")
    messages = candidate.get("messages")
    if (
        not isinstance(text, str)
        or len(text) > 80
        or candidate.get("attachments")
        or candidate.get("messageCount", 1) != 1
        or not isinstance(messages, list)
        or len(messages) != 1
        or not isinstance(messages[0], dict)
    ):
        return None
    message = messages[0]
    if (
        message.get("attachments")
        or message.get("sender") != candidate.get("sender")
        or message.get("id") != candidate.get("messageId")
        or message.get("text") != text
    ):
        return None
    for pattern in _BRANCH_REQUESTS:
        match = pattern.fullmatch(text.strip())
        if match:
            period = match.group(1)
            return f"查找{_PERIOD_ALIASES.get(period, period)}的分支"
    return None


def _id(value: Any) -> int | None:
    if type(value) is int and 0 < value <= 2**63 - 1:
        return value
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value):
        return _id(int(value))
    return None


def _conversation(candidate: dict[str, Any]) -> str:
    group = candidate.get("groupId")
    session = candidate.get("sessionId")
    if candidate.get("direct") is True and not group and isinstance(session, str) and session:
        return f"direct:{session}"
    if candidate.get("direct") is False and isinstance(group, str) and group and not group.startswith("direct:"):
        return group
    return ""


def in_scope(config: dict, candidate: dict) -> bool:
    if not config.get("enabled"):
        return False
    allowed = config.get("allowedSenders") or []
    if allowed and candidate.get("sender") not in allowed:
        return False
    if candidate.get("direct"):
        return bool(config.get("directMessages"))
    gid = candidate.get("groupId")
    if any(isinstance(g, dict) and g.get("groupId") == gid and g.get("listen") == "mention"
           for g in config.get("groups") or []) and not candidate.get("mentioned"):
        return False

    def ids(key):
        return [str(g.get("groupId") if isinstance(g, dict) else g) for g in config.get(key) or []]
    return bool(gid and gid not in ids("excludedGroups") and
                (config.get("allGroups") or gid in ids("groups")))


def _timestamp(value: Any) -> float:
    if type(value) not in (int, float) or not 0 < value <= 1e15 or not math.isfinite(value):
        return 0
    return value / 1000 if value > 1e11 else value


def _rules(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        raise ValueError("rules must be a list")
    pairs: set[tuple[str, str]] = set()
    for rule in value:
        if not isinstance(rule, dict):
            raise ValueError("each rule requires a conversationId and sender")
        conversation, sender = rule.get("conversationId"), rule.get("sender")
        if any(not isinstance(item, str) or not item.strip() or len(item) > 128 for item in (conversation, sender)):
            raise ValueError("each rule requires a conversationId and sender")
        if conversation.strip() == "direct:" or sender.strip() == "未知发送人":
            raise ValueError("rules require known conversation and sender IDs")
        pairs.add((conversation.strip(), sender.strip()))
    return [{"conversationId": conversation, "sender": sender} for conversation, sender in sorted(pairs)]


def _decision(candidate_id: int | None, status: str, reason: str = "") -> dict[str, Any]:
    return {"candidateId": candidate_id, "status": status, "reason": reason, "taskId": ""}


class InboxPolicy:
    """Authorize a fixed branch recall operation and track it in FA-owned state.

    The callback receives only a candidate ID and a canonical query, and returns
    an FA task ID as {"task_id": "..."} or raises on failure. Capacity is fixed
    and there is no automatic retry for an admitted candidate. A deferred
    candidate can be offered again on the next source poll.
    """

    def __init__(
        self,
        *,
        state_path: Path | str,
        dispatch: Callable[[int, str], dict[str, Any]],
        max_workers: int = 2,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if type(max_workers) is not int or not 1 <= max_workers <= 4:
            raise ValueError("max_workers must be between 1 and 4")
        self._path = Path(state_path).expanduser()
        self._dispatch = dispatch
        self._clock = clock
        self._max_workers = max_workers
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="fa-inbox")
        self._lock = threading.RLock()
        self._inflight = 0
        self._initialized = False
        self._closed = False

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        if not self._initialized:
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self._path, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
        with closing(sqlite3.connect(self._path, timeout=2)) as db, db:
            db.row_factory = sqlite3.Row
            if not self._initialized:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS settings (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        config TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS decisions (
                        candidateId INTEGER PRIMARY KEY,
                        conversation TEXT NOT NULL,
                        messageId TEXT,
                        status TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        taskId TEXT NOT NULL DEFAULT '',
                        updatedAt REAL NOT NULL,
                        UNIQUE (conversation, messageId)
                    );
                """)
                self._initialized = True
            yield db

    @staticmethod
    def _get_config(db: sqlite3.Connection | None = None) -> dict[str, Any]:
        row = db.execute("SELECT config FROM settings WHERE id = 1").fetchone() if db else None
        if row:
            return json.loads(row["config"])
        return {"enabled": False, "rules": [], "enabledSince": 0}

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            if not self._path.exists():
                return self._get_config()
            with self._db() as db:
                return self._get_config(db)

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        if "enabled" in patch and type(patch["enabled"]) is not bool:
            raise ValueError("enabled must be a boolean")
        new_rules = _rules(patch["rules"]) if "rules" in patch else None
        with self._lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            config = self._get_config(db)
            enabled = patch.get("enabled", config["enabled"])
            rules = config["rules"] if new_rules is None else new_rules
            if enabled and not rules:
                raise ValueError("add at least one conversation and sender before enabling")
            if enabled and (not config["enabled"] or rules != config["rules"]):
                config["enabledSince"] = self._clock()
            if not enabled:
                config["enabledSince"] = 0
            config.update(enabled=enabled, rules=rules)
            db.execute("INSERT OR REPLACE INTO settings (id, config) VALUES (1, ?)", (json.dumps(config),))
            return config

    @staticmethod
    def _status(db: sqlite3.Connection, candidate_id: int) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT candidateId, status, reason, taskId, updatedAt FROM decisions WHERE candidateId = ?",
            (candidate_id,),
        ).fetchone()
        return dict(row) if row else None

    def status(self, candidate_id: int | str) -> dict[str, Any] | None:
        candidate_id = _id(candidate_id)
        with self._lock:
            if candidate_id is None or not self._path.exists():
                return None
            with self._db() as db:
                self._expire_running(db, self._clock())
                return self._status(db, candidate_id)

    @staticmethod
    def _expire_running(db: sqlite3.Connection, now: float) -> None:
        db.execute(
            """UPDATE decisions SET status = 'failed', reason = 'dispatch_interrupted', updatedAt = ?
               WHERE status = 'running' AND updatedAt < ?""",
            (now, now - _WORKER_EXPIRY_SECONDS),
        )

    def still_allowed(self, candidate: dict, query: str) -> bool:
        config = self.get_config()
        return (config["enabled"] and candidate.get("status") == "pending"
                and {"conversationId": _conversation(candidate), "sender": candidate.get("sender")} in config["rules"]
                and _timestamp(candidate.get("firstTimestamp", candidate.get("timestamp"))) > config["enabledSince"]
                and _canonical_query(candidate) == query)

    def submit(self, candidate: dict[str, Any]) -> dict[str, Any]:
        candidate_id = _id(candidate.get("id"))
        if candidate_id is None or candidate.get("source", "local_inbox") != "local_inbox":
            return _decision(candidate_id, "review", "invalid_candidate")
        with self._lock:
            if self._closed or not self._path.exists():
                return _decision(candidate_id, "disabled")
            with self._db() as db:
                outcome, query = self._claim(db, candidate, candidate_id)
            if query is not None:
                self._inflight += 1
                try:
                    self._executor.submit(self._run, candidate_id, query)
                except RuntimeError:
                    self._inflight -= 1
                    return self._record_result(candidate_id, "", "dispatch_unavailable")
            return outcome

    def _claim(
        self, db: sqlite3.Connection, candidate: dict[str, Any], candidate_id: int,
    ) -> tuple[dict[str, Any], str | None]:
        db.execute("BEGIN IMMEDIATE")
        config = self._get_config(db)
        if config.get("enabled") is not True:
            return _decision(candidate_id, "disabled"), None
        now = self._clock()
        self._expire_running(db, now)
        previous = self._status(db, candidate_id)
        if previous is not None:
            return previous, None
        if candidate.get("status") != "pending":
            return _decision(candidate_id, "review", "already_reviewed"), None
        conversation = _conversation(candidate)
        if {"conversationId": conversation, "sender": candidate.get("sender")} not in config["rules"]:
            return _decision(candidate_id, "review", "scope_not_allowed"), None
        ts = _timestamp(candidate.get("timestamp"))
        first_ts = _timestamp(candidate.get("firstTimestamp", ts))
        if not ts or not first_ts or min(ts, first_ts) <= config["enabledSince"] or ts > now + _MAX_FUTURE_SECONDS:
            return _decision(candidate_id, "review", "outside_opt_in_window"), None

        message_id = candidate.get("messageId")
        if not isinstance(message_id, str) or not message_id.strip() or len(message_id) > 256:
            message_id = None
        if message_id and db.execute(
            "SELECT 1 FROM decisions WHERE conversation = ? AND messageId = ?", (conversation, message_id),
        ).fetchone():
            return _decision(candidate_id, "review", "duplicate_message"), None

        query = _canonical_query(candidate) if message_id else None
        status, reason = ("running", "") if query is not None else ("review", "unsupported_request")
        if query is not None:
            running = db.execute("SELECT COUNT(*) FROM decisions WHERE status = 'running'").fetchone()[0]
            if max(running, self._inflight) >= self._max_workers:
                return _decision(candidate_id, "deferred", "worker_limit"), None
        db.execute(
            """INSERT INTO decisions (candidateId, conversation, messageId, status, reason, updatedAt)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (candidate_id, conversation, message_id, status, reason, now),
        )
        return self._status(db, candidate_id), query

    def _record_result(self, candidate_id: int, task_id: str, reason: str) -> dict[str, Any]:
        status = "completed" if task_id else "failed"
        with self._lock, self._db() as db:
            db.execute(
                """UPDATE decisions SET status = ?, reason = ?, taskId = ?, updatedAt = ?
                   WHERE candidateId = ? AND status = 'running'""",
                (status, reason, task_id, self._clock(), candidate_id),
            )
            return self._status(db, candidate_id)

    def _run(self, candidate_id: int, query: str) -> None:
        task_id = ""
        reason = "dispatch_failed"
        try:
            result = self._dispatch(candidate_id, query)
            result_id = result.get("task_id") if isinstance(result, dict) else None
            if isinstance(result_id, str) and result_id.strip() and len(result_id) <= 128:
                task_id, reason = result_id, ""
        except Exception:
            # Keep external exception text, which may include input data, out of the inbox state.
            pass
        finally:
            with self._lock:
                self._inflight -= 1
                self._record_result(candidate_id, task_id, reason)

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=True)
