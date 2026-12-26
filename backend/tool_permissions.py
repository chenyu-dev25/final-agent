"""One-shot desktop decisions for a live ACP call. Never persisted or replayed."""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from engine import RUNNING

DECLINED = "你已拒绝本次工具请求，这一步未执行。"
EXPIRED = "本次工具请求已超时，这一步未执行。"


@dataclass
class _Pending:
    session: str
    round: int
    tool: str
    detail: str
    current: Callable[[], bool]
    deadline: float
    id: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    answered: threading.Event = field(default_factory=threading.Event)
    allow: bool = False


class ToolPermissions:
    def __init__(self, timeout=120):
        self.timeout = timeout
        self._lock = threading.Lock()
        self._pending = {}

    def request(self, task, info, current):
        """Only True grants access. None means timeout or lost worker."""
        item = _Pending(task.session_id, task.round, info["tool"], info["detail"],
                        current, time.monotonic() + self.timeout)
        if not current():
            return None
        with self._lock:
            if task.id in self._pending:
                return None
            self._pending[task.id] = item
        try:
            while current():
                remaining = item.deadline - time.monotonic()
                if remaining <= 0:
                    return None
                if item.answered.wait(min(remaining, .2)):
                    return item.allow if current() else None
        finally:
            with self._lock:
                del self._pending[task.id]

    def attach(self, rows):
        with self._lock:
            if not self._pending:
                return
            for row in rows:
                p = self._pending.get(row["id"])
                if (p and not p.answered.is_set() and row["state"] == RUNNING
                        and p.session == row["session_id"] and p.round == row["round"]
                        and time.monotonic() < p.deadline):
                    row["permission"] = dict(id=p.id, round=p.round, tool=p.tool, detail=p.detail)

    def respond(self, data):
        if (not isinstance(data, dict) or type(data.get("round")) is not int
                or type(data.get("allow")) is not bool
                or not isinstance(data.get("task_id"), str) or not isinstance(data.get("id"), str)):
            raise ValueError()
        with self._lock:
            item = self._pending.get(data["task_id"])
            if not item or item.id != data["id"] or item.round != data["round"]:
                return False
        # Never call the engine/adapter while holding the pending map lock.
        if not item.current():
            return False
        with self._lock:
            if (self._pending.get(data["task_id"]) is not item or item.answered.is_set()
                    or time.monotonic() >= item.deadline):
                return False
            item.allow = data["allow"]
            item.answered.set()
            return True
