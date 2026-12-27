"""server.py 续跑整合的确定性测试（内存 Engine + 本地替身，不联网）。

保持旧 API 形状：直接 import server 并替换 _engine/_adapter/_router_llm
（老测试同款姿势）。覆盖：

  - _router_context：最近的 user/router/delivery；排除当前与尚未路由的输入
  - handle_line fallback attach：直选『再做』仍继续，包括 INTERRUPTED 恢复的任务
  - 显式新任务短语覆盖挂选的 task_hint（不追加到旧任务）
  - /api/send 的语义：terminal 不再绕过 Router 直接 append（via handle_line）
  - handle_stop：STOPPING→STOPPED，绕过慢队列；worker 迟到结果被抑制
  - append_event 持久化：非 delta 落 SQLite、delta 跳过、seq 单调可从 store 重建
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import server
from adapters import PiResult
from engine import (COMPLETED, FAILED, INTERRUPTED, RUNNING, STOPPED,
                    STOPPING, Engine)
from router_llm import RouterLLM
from state_store import StateStore, workspace_sequence


class _FakeAdapter:
    def __init__(self) -> None:
        self.runs = 0
        self.stops = 0

    def run(self, *a, **k) -> PiResult:
        self.runs += 1
        return PiResult(True, "done")

    def stop(self, *a, **k) -> bool:
        self.stops += 1
        return True


def _swap(saved, events, seq):
    """把 server 全局换成隔离的内存状态，返回恢复闭包。"""
    def restore():
        server._engine, server._adapter, server._router_llm = saved
        server._events.clear()
        server._events.extend(events)
        server._event_seq = seq

    server._events = []
    server._event_seq = 0
    return restore


class RouterContextTests(unittest.TestCase):
    def setUp(self):
        self.saved = (server._engine, server._adapter, server._router_llm)
        self.events = list(server._events)
        self.seq = server._event_seq
        server._engine = Engine()
        server._adapter = None
        server._router_llm = RouterLLM()  # 未配置 → 确定性 fallback

    def tearDown(self):
        server._engine, server._adapter, server._router_llm = self.saved
        server._events.clear()
        server._events.extend(self.events)
        server._event_seq = self.seq

    def _emit(self, kind, text, request_id=None, task_id=None):
        server.append_event(kind, text, request_id=request_id, task_id=task_id)

    def test_bounded_recall_excludes_current_and_queued(self):
        engine = server._engine
        q = engine.create("排队任务")
        engine.append(q.id, "排队那条", request_id="req-queued")
        self._emit("user", "第一条", request_id="req-1")
        self._emit("router", "回一", request_id="req-1")
        self._emit("delivery", json.dumps({"text": "交付一"}), task_id="t1")
        self._emit("user", "排队那条", request_id="req-queued")  # 未处理，排除
        self._emit("user", "当前这条", request_id="req-current")
        self._emit("user", "还没有路由的下一条", request_id="req-next")

        ctx = server._router_context(exclude_request_id="req-current")
        self.assertEqual(ctx, [
            {"role": "user", "content": "第一条"},
            {"role": "assistant", "content": "回一"},
            {"role": "assistant", "content": "交付一"},
        ])

    def test_no_current_id_keeps_last_two(self):
        self._emit("user", "m1")
        self._emit("router", "m2")
        self._emit("user", "m3")
        self._emit("delivery", json.dumps({"text": "m4"}))
        ctx = server._router_context(max_messages=2)
        self.assertEqual(len(ctx), 2)
        self.assertEqual([c["content"] for c in ctx], ["m3", "m4"])


class ContinueTests(unittest.TestCase):
    def setUp(self):
        self.saved = (server._engine, server._adapter, server._router_llm)
        self.events = list(server._events)
        self.seq = server._event_seq
        server._engine = Engine()
        server._adapter = _FakeAdapter()
        server._router_llm = RouterLLM()  # fallback：attach(继续) 或 accept(新任务)
        server._events = []

    def tearDown(self):
        server._engine, server._adapter, server._router_llm = self.saved
        server._events.clear()
        server._events.extend(self.events)
        server._event_seq = self.seq

    def test_fallback_continue_restored_interrupted(self):
        """INTERRUPTED（重启恢复）任务直选『再做』：继续而不是只读。"""
        engine = server._engine
        task = engine.create("写一份报告")
        engine.mark_running(task.id)
        task.state = INTERRUPTED  # 模拟 store 恢复后未续问的任务
        prior = task.state
        server.handle_line("再做", task_hint=task.id)
        self.assertEqual(engine.get(task.id).state, RUNNING)
        self.assertIn("再做", engine.get(task.id).appends)
        self.assertEqual(prior, INTERRUPTED)

    def test_fallback_continue_completed_requeues_round(self):
        """直选已终态任务继续：不是 bypass（Router 决定 attach），重开一轮。"""
        engine = server._engine
        task = engine.create("先算 1+1")
        engine.mark_running(task.id)
        engine.report(task.id, True, "已算完")
        self.assertEqual(task.state, COMPLETED)
        server.handle_line("再算 2+2", task_hint=task.id)
        self.assertEqual(engine.get(task.id).state, RUNNING)
        self.assertIn("再算 2+2", engine.get(task.id).appends)

    def test_explicit_new_phrase_overrides_hint(self):
        """显式新任务短语覆盖挂选 task_hint：另起，不追加到旧任务。"""
        engine = server._engine
        old = engine.create("旧任务")
        server.handle_line("另起一个新任务", task_hint=old.id)
        self.assertEqual(old.appends, [])
        new_ids = [t.id for t in engine.snapshot() if t.id != old.id]
        self.assertTrue(new_ids)

    def test_run_one_round_aborts_on_stopping(self):
        """stop 后（STOPPING）_run_one_round 不开跑新轮，也不 relay 迟到结果。"""
        engine = server._engine
        task = engine.create("慢慢算")
        engine.mark_running(task.id)
        engine.begin_stop(task.id)
        adapter = server._adapter
        before_events = len(server._events)
        # 直接调 _run_one_round：应在启动守卫处短路，不进 adapter.run
        ok = server._run_one_round(task.id, "input", 0, None)
        self.assertFalse(ok)
        self.assertEqual(adapter.runs, 0)
        self.assertEqual(len(server._events), before_events)  # 无任何 delivery/delta


class StopTests(unittest.TestCase):
    def setUp(self):
        self.saved = (server._engine, server._adapter, server._router_llm)
        self.events = list(server._events)
        self.seq = server._event_seq
        server._engine = Engine()
        server._adapter = _FakeAdapter()
        server._router_llm = RouterLLM()
        server._events = []

    def tearDown(self):
        server._engine, server._adapter, server._router_llm = self.saved
        server._events.clear()
        server._events.extend(self.events)
        server._event_seq = self.seq

    def test_stop_sync_via_stopping_finishes_stopped(self):
        """handle_stop：begin_stop 过渡 + kill + finish_stop → STOPPED，且幂等。"""
        engine = server._engine
        task = engine.create("任务")
        engine.mark_running(task.id)
        server.handle_stop(task.id)
        self.assertEqual(engine.get(task.id).state, STOPPED)
        self.assertGreaterEqual(server._adapter.stops, 1)
        # 重复 stop 幂等：仍是 STOPPED，不抛
        server.handle_stop(task.id)
        self.assertEqual(engine.get(task.id).state, STOPPED)

    def test_stop_clears_queued_appends_prevent_relaunch(self):
        """stop 清掉未执行的排队输入：已取消任务不再被 launch 续跑。"""
        engine = server._engine
        task = engine.create("任务")
        engine.mark_running(task.id)
        engine.append(task.id, "排队中", request_id="req-q")
        self.assertEqual(len(task.append_requests), 1)
        server.handle_stop(task.id)
        self.assertEqual(engine.get(task.id).state, STOPPED)
        self.assertEqual(task.appends, [])
        self.assertEqual(task.append_requests, [])
        # 已停止后 append 被拒
        self.assertIsNone(engine.append(task.id, "不该继续"))
        self.assertEqual(task.appends, [])


class PersistenceTests(unittest.TestCase):
    def test_recover_completed_delivery_once_after_restart(self):
        saved = (server._engine, server._events, server._event_seq)
        try:
            server._engine = Engine()
            server._events = []
            server._event_seq = 0
            task = server._engine.create("写入报告", request_id="req-report")
            artifacts = [{"name": "报告.md"}]
            server._engine.report(task.id, True, "写完了", artifacts=artifacts)
            server._recover_deliveries()
            server._recover_deliveries()
            self.assertEqual(len(server._events), 1)
            delivery = json.loads(server._events[0]["text"])
            self.assertEqual(delivery["request_id"], "req-report")
            self.assertEqual(delivery["artifacts"], artifacts)
        finally:
            server._engine, server._events, server._event_seq = saved

    def test_non_delta_persisted_delta_skipped_seq_monotonic(self):
        saved_store = server._state_store
        saved = (server._engine, server._events, server._event_seq)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                store = StateStore(os.path.join(tmp, "state.sqlite3"))
                server._state_store = store
                server._events = []
                server._event_seq = 0
                with patch.object(server.time, "time", return_value=100.25):
                    server.append_event("user", "第一条", request_id="req-1")
                server.append_event("task_delta", "task-0001:x")          # 跳过
                server.append_event("delivery_delta", "task-0001:0:hi")   # 跳过
                server.append_event("delivery", "交付", task_id="task-0001")
                # 只落非 delta 事件，保持 seq 顺序
                self.assertEqual(store.load_events(), [
                    {"seq": 1, "kind": "user", "text": "第一条", "request_id": "req-1", "time": 100.25},
                    {"seq": 4, "kind": "delivery", "text": "交付", "task_id": "task-0001"},
                ])
                # seq 单调持续推进（delta 也占序号，只是不落库）
                self.assertEqual(server._event_seq, 4)
                # 模拟重启：从 store 重建事件流并恢复单调 seq
                server._events[:] = store.load_events()
                server._event_seq = max(e["seq"] for e in server._events)
                self.assertEqual([e["kind"] for e in server._events], ["user", "delivery"])
                self.assertEqual(server._event_seq, 4)
                store.close()
        finally:
            server._state_store = saved_store
            server._engine, server._events, server._event_seq = saved

    def test_first_seq_integration_with_workspace_sequence(self):
        """持久化 + workspace 占用：新 DB 不重号撞旧任务目录路径。"""
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out")
            os.makedirs(os.path.join(out, "task-0002"))
            os.makedirs(os.path.join(out, "task-0100"))
            store = StateStore(os.path.join(tmp, "state.sqlite3"))
            engine = Engine(store=store, first_seq=workspace_sequence(out))
            self.assertEqual(engine.create("a").id, "task-0101")
            # 持久化的任务 id 优先于 first_seq（不覆盖已存 id）
            engine.create("b")
            self.assertEqual(engine.create("c").id, "task-0103")
            store.close()


if __name__ == "__main__":
    unittest.main()
