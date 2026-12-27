"""Local five-field cron schedules and at-most-once dispatch per minute."""
from __future__ import annotations

from contextlib import contextmanager
import datetime as _dt
import json
import os
import re
import stat
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from settings_storage import write_settings

try:
    import fcntl
except ImportError:  # Serialise threads even on systems without flock.
    fcntl = None

DEFAULT_AUTOMATIONS_PATH = Path.home() / ".fa" / "automations.json"
_FIELDS = (("分钟", 0, 59), ("小时", 0, 23), ("日期", 1, 31), ("月份", 1, 12), ("星期", 0, 7))
_PART = re.compile(r"(\*|[0-9]{1,2})(?:-([0-9]{1,2}))?(?:/([0-9]{1,2}))?")


def _parse_cron(expr: str) -> list[set[int]]:
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError("Cron 表达式必须为 5 段（分 时 日 月 周）")
    fields = []
    for part, (label, minimum, maximum) in zip(parts, _FIELDS):
        values = set()
        for token in part.split(","):
            match = _PART.fullmatch(token)
            if not match:
                raise ValueError(f"Cron {label}格式错误")
            start, end, step = match.groups()
            if (start == "*" and end) or (start != "*" and step and not end):
                raise ValueError(f"Cron {label}请对 * 或范围设置步长")
            lo = minimum if start == "*" else int(start)
            hi = maximum if start == "*" else int(end or start)
            stride = int(step or 1)
            if not minimum <= lo <= hi <= maximum or not stride:
                raise ValueError(f"Cron {label}取值应在 {minimum} 至 {maximum} 之间，步长应大于 0")
            values.update(range(lo, hi + 1, stride))
        fields.append(values)
    # Expand ranges and steps before treating Sunday 7 as Sunday 0.
    if 7 in fields[-1]:
        fields[-1].add(0)
    return fields


def cron_matches(cron_expr: str, dt: Optional[_dt.datetime] = None) -> bool:
    """Use local time and keep the existing requirement that all five fields match."""
    try:
        fields = _parse_cron(cron_expr or "")
    except ValueError:
        return False
    now = dt or _dt.datetime.now()
    values = (now.minute, now.hour, now.day, now.month, now.isoweekday() % 7)
    return all(value in field for value, field in zip(values, fields))


class AutomationManager:
    _lock = threading.Lock()

    def __init__(self, *, path: Optional[Path | str] = None) -> None:
        env_p = os.environ.get("FA_AUTOMATIONS_PATH")
        self._path = Path(path or env_p or DEFAULT_AUTOMATIONS_PATH).expanduser()

    def _read(self) -> list[dict[str, Any]]:
        try:
            items = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (ValueError, RecursionError) as exc:
            raise OSError("无法解析定时任务配置") from exc
        if not isinstance(items, list) or not all(
                isinstance(x, dict) and isinstance(x.get("id"), str) and x["id"] for x in items):
            raise OSError("无效的定时任务配置")
        if len({x["id"] for x in items}) != len(items):
            raise OSError("定时任务编号重复")
        return items

    @contextmanager
    def _edit(self):
        # The settings file is atomically replaced. Lock a stable sibling so
        # instances sharing this file cannot reserve the same job twice.
        with self._lock:
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock = self._path.with_name("." + self._path.name + ".lock")
            fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError("定时任务锁无效")
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                original = self._read()
                items = [dict(x) for x in original]
                yield items
                if items != original:
                    write_settings(self._path, items)
            finally:
                os.close(fd)

    def list(self) -> list[dict[str, Any]]:
        try:
            return self._read()
        except OSError:
            # Never dispatch a cached copy or overwrite unreadable schedules.
            return []

    def get(self, auto_id: str) -> Optional[dict[str, Any]]:
        return next((x for x in self.list() if x["id"] == auto_id), None)

    def upsert(self, data: dict[str, Any]) -> dict[str, Any]:
        name = str(data.get("name") or "").strip()
        cron = str(data.get("cron", "0 9 * * *")).strip()
        prompt = str(data.get("prompt") or "").strip()
        if not name or not prompt:
            raise ValueError("名称和指令不能为空")
        _parse_cron(cron)
        rt = str(data.get("runtime") or "default").strip().lower()
        if rt not in ("default", "pi", "claude", "codex"):
            raise ValueError("请选择有效的执行器")
        ws = str(data.get("workspace") or "").strip()
        if "enabled" in data and not isinstance(data["enabled"], bool):
            raise ValueError("请检查定时任务的启用状态")
        aid = str(data.get("id") or "").strip() or ("auto-" + uuid.uuid4().hex[:8])
        with self._edit() as items:
            item = next((x for x in items if x["id"] == aid), None)
            if item is None:
                item = dict(id=aid, createdAt=time.time(), lastRunAt=0.0, lastTaskId="")
                items.insert(0, item)
            item.update(name=name, cron=cron, prompt=prompt, runtime=rt, workspace=ws,
                        enabled=data.get("enabled", item.get("enabled", True)), updatedAt=time.time())
            return item

    def toggle(self, auto_id: str, enabled: Optional[bool] = None) -> Optional[dict[str, Any]]:
        if enabled is not None and not isinstance(enabled, bool):
            return None
        with self._edit() as items:
            for x in items:
                if x["id"] == auto_id:
                    value = (not x.get("enabled", True)) if enabled is None else enabled
                    x.update(enabled=value, updatedAt=time.time())
                    return x
            return None

    def delete(self, auto_id: str) -> bool:
        with self._edit() as items:
            before = len(items)
            items[:] = [x for x in items if x["id"] != auto_id]
            return len(items) != before

    def _record(self, auto_id, claim, **changes):
        with self._edit() as items:
            for item in items:
                if item["id"] != auto_id:
                    continue
                # A later run, deletion or recreation owns its own receipt.
                if claim and any(item.get(k) != claim.get(k) for k in ("createdAt", "lastMinute", "lastAttemptAt")):
                    return None
                item.update(lastAttemptAt=time.time(), **changes)
                return item

    def mark_failed(self, auto_id: str, exc: Exception, *, claim=None) -> str:
        message = str(exc) if isinstance(exc, ValueError) else "派发异常，请先检查任务列表"
        self._record(auto_id, claim, lastError=message)
        return message

    def mark_ran(self, auto_id: str, task_id: str = "", *, claim=None) -> Optional[dict[str, Any]]:
        changes = {"lastTaskId": task_id} if task_id else {}
        return self._record(auto_id, claim, lastRunAt=time.time(), lastError="", **changes)

    def _claim(self, planned, minute_key):
        with self._edit() as items:
            for item in items:
                # Another dispatch, edit or pause since the snapshot cancels this attempt.
                if item == planned:
                    item.update(lastMinute=minute_key, lastAttemptAt=time.time(),
                                lastError="尚未确认派发结果，请先检查任务列表")
                    return item

    def tick(self, dispatch_fn: Callable[[dict[str, Any]], str], *, now: Optional[_dt.datetime] = None) -> list[str]:
        """Reserve only the job about to run. A crash must not consume the rest of the batch."""
        dt = now or _dt.datetime.now()
        minute_key = dt.strftime("%Y-%m-%d %H:%M")
        fired_ids: list[str] = []
        for planned in self.list():
            if planned.get("enabled") is not True or str(planned.get("lastMinute") or "") >= minute_key:
                continue
            if not cron_matches(str(planned.get("cron") or ""), dt):
                continue
            item = self._claim(planned, minute_key)
            if not item:
                continue
            # Release both locks before calling the worker. No replay after an
            # uncertain launch, even if the receipt cannot be written to disk.
            try:
                tid = dispatch_fn(dict(item))
                if not isinstance(tid, str) or not tid.strip():
                    raise ValueError("未收到任务编号，请先检查任务列表")
            except Exception as exc:
                self.mark_failed(item["id"], exc, claim=item)
            else:
                self.mark_ran(item["id"], tid, claim=item)
                fired_ids.append(item["id"])
        return fired_ids
