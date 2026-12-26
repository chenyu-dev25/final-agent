"""FA Effects — dsh app/effects.ts 的 Python 版（支持 SQLite 持久化副作用队列）。

对齐 dsh 的持久化 Outbox 语义：
- 传入 StateStore 时，enqueue 落盘到 SQLite `effects` 表，同 (kind, key) 自动 coalescing；
- 后台专职消费线程按 due 时间 FIFO 认领执行，失败按指数退避重试，重启后未完成队列不丢失；
- 不传 StateStore（如 TUI 内存模式）时平滑退化为轻量内存队列。

kind 语义（对齐 dsh）：
    launch — 启动一轮 worker（pi）
    relay  — 把一条主会话消息送去显示
"""
from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Optional

if TYPE_CHECKING:
    from state_store import StateStore

Handler = Callable[[dict], None]


@dataclass
class _Row:
    kind: str
    key: str
    payload: dict
    seq: int


class Effects:
    """持久化 / 内存双模副作用队列：FIFO、coalescing、失败指数退避重试。"""

    def __init__(
        self,
        worker_per_kind: int = 2,
        store: Optional["StateStore"] = None,
        max_attempts: int = 3,
        base_backoff_sec: float = 1.5,
    ) -> None:
        self._handlers: dict[str, Handler] = {}
        self._store = store
        self._max_attempts = max(1, int(max_attempts))
        self._base_backoff_sec = max(0.05, float(base_backoff_sec))
        self._q: "queue.Queue[_Row | None]" = queue.Queue()
        self._seq = 0
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending: set[str] = set()
        self._threads: list[threading.Thread] = []
        self._worker_per_kind = worker_per_kind
        self._closed = False
        self._in_flight = 0

    def attach_store(self, store: "StateStore") -> None:
        """在 server 启动初始化 StateStore 后绑定持久化存储。"""
        with self._cond:
            self._store = store
            self._cond.notify_all()

    def handle(self, kind: str, fn: Handler) -> None:
        self._handlers[kind] = fn

    def enqueue(self, kind: str, key: str, payload: dict, delay_sec: float = 0.0) -> None:
        """入队即返回；同 (kind, key) 未消费时覆盖（对齐 dsh 的 coalescing）。"""
        store = self._store
        if store is not None:
            store.enqueue_effect(kind, key, payload, delay_sec=delay_sec)
            with self._cond:
                self._cond.notify_all()
            return
        with self._lock:
            self._seq += 1
            self._pending.add(f"{kind}:{key}")
            self._q.put(_Row(kind=kind, key=key, payload=payload, seq=self._seq))

    def start(self) -> None:
        if self._store is not None:
            self._store.recover_stale_effects()
        self._closed = False
        target = self._loop_sqlite if self._store is not None else self._loop_mem
        for i in range(self._worker_per_kind + 1):
            t = threading.Thread(target=target, name=f"effects-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def _loop_sqlite(self) -> None:
        while True:
            store = self._store
            if self._closed or store is None:
                return
            row = store.claim_due_effect()
            if row is None:
                with self._cond:
                    if self._closed:
                        return
                    self._cond.wait(timeout=0.25)
                continue
            with self._cond:
                self._in_flight += 1
            fn = self._handlers.get(row["kind"])
            try:
                if fn is not None:
                    fn(row["payload"])
                store.complete_effect(row["id"])
            except Exception as exc:
                store.fail_effect(
                    row["id"],
                    str(exc),
                    attempts=row["attempts"],
                    max_attempts=self._max_attempts,
                    base_backoff_sec=self._base_backoff_sec,
                )
            finally:
                with self._cond:
                    self._in_flight = max(0, self._in_flight - 1)
                    self._cond.notify_all()

    def _loop_mem(self) -> None:
        while True:
            row = self._q.get()
            if row is None:
                return
            fn = self._handlers.get(row.kind)
            try:
                if fn is not None:
                    fn(row.payload)
            except Exception:
                pass
            finally:
                with self._lock:
                    self._pending.discard(f"{row.kind}:{row.key}")
                self._q.task_done()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        if self._store is None:
            for _ in self._threads:
                self._q.put(None)

        # SQLite consumers must stop before their owner closes the database.
        if self._store is not None:
            for thread in self._threads:
                if thread is not threading.current_thread():
                    thread.join()

    def drain(self, timeout: float = 10.0) -> None:
        """等队列里所有未消费行处理完（退出前收尾用）。"""
        if self._store is None:
            self._q.join()
            return
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._store.pending_effect_count() == 0 and self._in_flight == 0:
                return
            time.sleep(0.05)


def make_launch_effect(engine, launch_worker: Callable[[str], None], *, queued=False) -> Handler:
    """launch 的 handler：标记运行并交给执行层（对齐 dsh 的 DshExecutor.start → effects）。"""
    def handler(payload: dict) -> None:
        task_id = payload["task_id"]
        if not queued:  # A queued launcher marks running only after acquiring a slot.
            engine.mark_running(task_id)
        launch_worker(task_id)
    return handler


def make_relay_effect(print_main: Callable[[str], None]) -> Handler:
    """relay 的 handler：把消息送进主会话（MVP = TUI 打印；dsh = Sessions.prompt(steer)）。"""
    def handler(payload: dict) -> None:
        print_main(payload["text"])
    return handler
