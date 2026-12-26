"""Lightweight local Cron Automation manager for Final Agent.

Stores user-defined scheduled automations in `~/.fa/automations.json`, evaluates
standard 5-field cron expressions (`min hour dom month dow`) in local time, and
dispatches due jobs to the selected Agent runtime (`pi` / `claude` / `codex`).
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from settings_storage import write_settings

DEFAULT_AUTOMATIONS_PATH = Path.home() / ".fa" / "automations.json"


def _match_field(expr: str, val: int, *, min_v: int, max_v: int, is_dow: bool = False) -> bool:
    expr = (expr or "*").strip()
    if expr == "*":
        return True
    for part in expr.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            try:
                step = max(1, int(step_s))
            except ValueError:
                continue
        else:
            base = part
        if base == "*":
            if (val - min_v) % step == 0:
                return True
            continue
        if "-" in base:
            lo_s, hi_s = base.split("-", 1)
            try:
                lo, hi = int(lo_s), int(hi_s)
            except ValueError:
                continue
            if is_dow:
                if lo == 7:
                    lo = 0
                if hi == 7:
                    hi = 0
            if lo <= val <= hi and (val - lo) % step == 0:
                return True
        else:
            try:
                n = int(base)
            except ValueError:
                continue
            if is_dow and n == 7:
                n = 0
            if val == n:
                return True
    return False


def cron_matches(cron_expr: str, dt: Optional[_dt.datetime] = None) -> bool:
    """Return True if a standard 5-field cron expression matches `dt` (local time)."""
    parts = (cron_expr or "").strip().split()
    if len(parts) != 5:
        return False
    now = dt or _dt.datetime.now()
    # Python weekday(): Mon=0..Sun=6 -> Cron dow: Sun=0, Mon=1..Sat=6
    cron_dow = (now.weekday() + 1) % 7
    return (
        _match_field(parts[0], now.minute, min_v=0, max_v=59)
        and _match_field(parts[1], now.hour, min_v=0, max_v=23)
        and _match_field(parts[2], now.day, min_v=1, max_v=31)
        and _match_field(parts[3], now.month, min_v=1, max_v=12)
        and _match_field(parts[4], cron_dow, min_v=0, max_v=6, is_dow=True)
    )


class AutomationManager:
    def __init__(self, *, path: Optional[Path | str] = None) -> None:
        self._lock = threading.RLock()
        env_p = os.environ.get("FA_AUTOMATIONS_PATH")
        self._path = Path(path or env_p or DEFAULT_AUTOMATIONS_PATH).expanduser()
        self._items: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        try:
            if self._path.is_file():
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    self._items = [dict(x) for x in raw if isinstance(x, dict) and x.get("id")]
        except Exception:
            self._items = []

    def _save(self, items: list[dict[str, Any]]) -> None:
        write_settings(self._path, items)
        self._items = items

    def _update(self, item, **changes):
        updated = {**item, **changes}
        self._save([updated if x is item else x for x in self._items])
        return dict(updated)

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(x) for x in self._items]

    def get(self, auto_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            for x in self._items:
                if x.get("id") == auto_id:
                    return dict(x)
            return None

    def upsert(self, data: dict[str, Any]) -> dict[str, Any]:
        name = str(data.get("name") or "").strip()
        cron = str(data.get("cron") or "0 9 * * *").strip()
        prompt = str(data.get("prompt") or "").strip()
        if not name or not prompt:
            raise ValueError("名称和指令不能为空")
        if len(cron.split()) != 5:
            raise ValueError("Cron 表达式必须为 5 段（分 时 日 月 周）")
        rt = str(data.get("runtime") or "default").strip().lower()
        if rt not in ("default", "pi", "claude", "codex"):
            raise ValueError("请选择有效的执行器")
        ws = str(data.get("workspace") or "").strip()
        enabled = bool(data.get("enabled", True))
        aid = str(data.get("id") or "").strip() or ("auto-" + uuid.uuid4().hex[:8])

        with self._lock:
            for x in self._items:
                if x.get("id") == aid:
                    return self._update(x, name=name, cron=cron, prompt=prompt, runtime=rt,
                                        workspace=ws, enabled=enabled, updatedAt=time.time())
            item = {
                "id": aid,
                "name": name,
                "cron": cron,
                "prompt": prompt,
                "runtime": rt,
                "workspace": ws,
                "enabled": enabled,
                "lastRunAt": 0.0,
                "lastTaskId": "",
                "createdAt": time.time(),
                "updatedAt": time.time(),
            }
            self._save([item, *self._items])
            return dict(item)

    def toggle(self, auto_id: str, enabled: Optional[bool] = None) -> Optional[dict[str, Any]]:
        with self._lock:
            for x in self._items:
                if x.get("id") == auto_id:
                    value = (not x.get("enabled", True)) if enabled is None else bool(enabled)
                    return self._update(x, enabled=value, updatedAt=time.time())
            return None

    def delete(self, auto_id: str) -> bool:
        with self._lock:
            before = len(self._items)
            remaining = [x for x in self._items if x.get("id") != auto_id]
            if len(remaining) != before:
                self._save(remaining)
                return True
            return False

    def mark_failed(self, auto_id: str, exc: Exception) -> str:
        message = str(exc) if isinstance(exc, ValueError) else "派发异常，请先检查任务列表"
        with self._lock:
            for item in self._items:
                if item.get("id") == auto_id:
                    self._update(item, lastAttemptAt=time.time(), lastError=message)
                    break
        return message

    def mark_ran(self, auto_id: str, task_id: str = "") -> Optional[dict[str, Any]]:
        with self._lock:
            for x in self._items:
                if x.get("id") == auto_id:
                    return self._update(x, lastRunAt=time.time(), lastAttemptAt=time.time(),
                                        lastError="", lastTaskId=task_id or x.get("lastTaskId", ""))
            return None

    def tick(self, dispatch_fn: Callable[[dict[str, Any]], str], *, now: Optional[_dt.datetime] = None) -> list[str]:
        """Check due automations and invoke `dispatch_fn(item) -> task_id` at most once per minute."""
        dt = now or _dt.datetime.now()
        minute_key = dt.strftime("%Y-%m-%d %H:%M")
        due: list[dict[str, Any]] = []
        with self._lock:
            planned = self.list()
            for x in planned:
                if not x.get("enabled"):
                    continue
                aid = str(x.get("id") or "")
                if x.get("lastMinute") == minute_key:
                    continue
                if cron_matches(str(x.get("cron") or ""), dt):
                    x["lastMinute"] = minute_key
                    due.append(dict(x))
            if due:
                self._save(planned)  # reserve this minute atomically before dispatch
        fired_ids: list[str] = []
        for item in due:
            try:
                tid = dispatch_fn(item) or ""
            except Exception as exc:
                self.mark_failed(item["id"], exc)
            else:
                self.mark_ran(item["id"], tid)
                fired_ids.append(item["id"])
        return fired_ids
