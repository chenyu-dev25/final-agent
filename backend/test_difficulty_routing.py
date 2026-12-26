"""Comprehensive tests for OpenSquilla-style difficulty routing, non-blocking background
workers, conversational task cut-off (stop), and user-pinned tier/model propagation."""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path

import adapters
import engine as engine_mod
import router_llm as router_llm_mod
import server
from effects import Effects, make_launch_effect
from state_store import StateStore
from tier_router import (
    classify_tier_heuristic,
    classify_with_squilla,
    default_squilla_asset_root,
    match_stop_intent,
    resolve_tier_and_model,
)


def _write_worker_script(folder: Path, name: str, body: str) -> str:
    p = folder / name
    p.write_text(body, encoding="utf-8")
    return str(p)


class DifficultyRouterUnitTests(unittest.TestCase):
    def test_heuristic_retains_existing_fallbacks(self):
        t1, _ = classify_tier_heuristic("帮我把这句话翻译成英文")
        t2, _ = classify_tier_heuristic("整理本周运营数据并输出一份运营周报")
        t3, _ = classify_tier_heuristic("排查 PR #1619 slice 边界单测失败根因并重构代码")
        self.assertEqual(t1, "fast")
        self.assertEqual(t2, "standard")
        self.assertEqual(t3, "pro")

    def test_fixed_tier_and_custom_model_override(self):
        dec = resolve_tier_and_model(
            "帮我润色一句话",
            tier_preference="pro",
            tier_models={"pro": "DeepSeek-V4-Pro"},
        )
        self.assertEqual(dec.tier, "pro")
        self.assertEqual(dec.mode, "fixed")
        self.assertEqual(dec.model, "deepseek-ai/DeepSeek-V4-Pro")
        self.assertIn("固定档位", dec.badge_text())
        self.assertIn("L3 强力", dec.badge_text())

    def test_real_local_squilla_router_onnx_lightgbm_inference(self):
        if not default_squilla_asset_root().is_dir():
            self.skipTest("SquillaRouter assets not installed locally")
        p_simple = classify_with_squilla("帮我把这句话翻译成英文：今天天气很好")
        p_complex = classify_with_squilla(
            "设计一个支持多租户高并发的分布式限流网关架构，给出 Go 核心代码、一致性哈希方案和压测报告"
        )
        self.assertIsNotNone(p_simple)
        self.assertIsNotNone(p_complex)
        self.assertEqual(p_simple.tier_code, "C0")
        self.assertEqual(p_simple.fa_tier, "fast")
        self.assertEqual(p_complex.tier_code, "C2")
        self.assertEqual(p_complex.fa_tier, "pro")
        dec = resolve_tier_and_model("复杂架构", squilla_pred=p_complex)
        self.assertEqual(dec.mode, "squilla")
        self.assertIn("SquillaRouter C2 → L3 强力", dec.badge_text())
        self.assertIn("DeepSeek-V4-Pro", dec.badge_text())

    def test_conversational_stop_intent_resolves_active_task(self):
        eng = engine_mod.Engine()
        t1 = eng.create("分析日志")
        eng.mark_running(t1.id)
        t2 = eng.create("写周报")
        eng.mark_running(t2.id)
        self.assertEqual(match_stop_intent("把刚才那个正在跑的任务停掉", eng.snapshot()), t2.id)
        self.assertEqual(match_stop_intent(f"取消 {t1.id}", eng.snapshot()), t1.id)
        self.assertEqual(match_stop_intent("停止任务 1", eng.snapshot()), t1.id)
        self.assertIsNone(match_stop_intent("帮我写个周报", eng.snapshot()))


class LiveAsyncRouterIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.old_out = os.environ.get("FA_OUT_DIR")
        os.environ["FA_OUT_DIR"] = str(self.tmp / "out")
        self._saved = {
            "store": server._state_store,
            "engine": server._engine,
            "adapter": server._adapter,
            "effects": server._effects,
            "router_llm": server._router_llm,
            "runtime_name": server._runtime_name,
        }
        self.store = StateStore(self.tmp / "state.sqlite3")
        self.addCleanup(self._cleanup_server)

        server._state_store = self.store
        server._engine = engine_mod.Engine(store=self.store)
        server._events.clear()
        server._event_seq = 0
        server._task_busy.clear()
        server._shutting_down.clear()
        server._router_loop_running.clear()
        server._runtime_name = "pi"

    def _cleanup_server(self):
        # Stop any active effects/workers BEFORE closing SQLite store
        try:
            if server._effects is not self._saved["effects"]:
                server._effects.close()
        except Exception:
            pass
        try:
            if server._adapter is not self._saved["adapter"]:
                server._adapter.shutdown()
        except Exception:
            pass
        deadline = time.monotonic() + 2.0
        while server._task_busy and time.monotonic() < deadline:
            time.sleep(0.02)
        server._state_store = self._saved["store"]
        server._engine = self._saved["engine"]
        server._adapter = self._saved["adapter"]
        server._effects = self._saved["effects"]
        server._router_llm = self._saved["router_llm"]
        server._runtime_name = self._saved["runtime_name"]
        server._events.clear()
        server._event_seq = 0
        self.store.close()
        if self.old_out is None:
            os.environ.pop("FA_OUT_DIR", None)
        else:
            os.environ["FA_OUT_DIR"] = self.old_out

    def test_non_blocking_background_dispatch_and_model_env_propagation(self):
        # Worker echoes FA_TASK_TIER and FA_TASK_MODEL after sleeping 0.6s
        worker_py = _write_worker_script(
            self.tmp,
            "echo_worker.py",
            (
                "import os, time\n"
                "time.sleep(0.5)\n"
                "print(f\"DONE tier={os.environ.get('FA_TASK_TIER')} model={os.environ.get('FA_TASK_MODEL')}\", flush=True)\n"
            ),
        )
        server._adapter = adapters.PiAdapter(cli=worker_py, timeout=15.0)
        eff = Effects(worker_per_kind=2, store=self.store)
        server._effects = eff
        eff.handle("launch", make_launch_effect(server._engine, server.launch_worker))
        eff.handle("relay", lambda p: server.append_event(p.get("kind") or "router", p["text"], request_id=p.get("request_id")))
        eff.start()
        self.addCleanup(eff.close)

        # Scripted small-model Router: routes complex code task to L3 pro, simple chat to ignore+answer
        def fake_tool_chat(messages, tools):
            last_user = messages[-1]["content"] if messages[-1]["role"] == "user" else ""
            if messages[-1]["role"] == "tool" or "worker_report" in last_user:
                return {"content": "", "tool_calls": []}
            if "你好" in last_user:
                return {
                    "content": "",
                    "tool_calls": [
                        {"id": "c1", "function": {"name": "orchestrator_route", "arguments": '{"decisions":[{"kind":"ignore","trigger_id":"r-chat","reason":"greeting"}]}'}},
                        {"id": "c2", "function": {"name": "orchestrator_reply", "arguments": '{"purpose":"answer","trigger_id":"r-chat","text":"你好！后台任务正在跑，随时可以聊。"}'}},
                    ],
                }
            if "重构" in last_user:
                return {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "c3",
                            "function": {
                                "name": "orchestrator_route",
                                "arguments": (
                                    '{"decisions":[{"kind":"accept","trigger_id":"r-code",'
                                    '"title":"重构鉴权模块","tier":"pro","routing_reason":"复杂代码重构",'
                                    '"acknowledgement":"收到，已在后台安排重构排查。"}]}'
                                ),
                            },
                        }
                    ],
                }
            return {"content": "", "tool_calls": []}

        server._router_llm = router_llm_mod.RouterLLM(tool_chat_fn=fake_tool_chat)

        # Warm up local SquillaRouter once so dispatch latency measures steady-state inference (~120ms)
        classify_with_squilla("warmup")

        # 1. Dispatch complex task — Router must return immediately without waiting 0.5s worker!
        t0 = time.monotonic()
        server.handle_line(
            "排查 PR #1619 slice 边界单测失败的根因，重构边界检查逻辑并补全多组边界单元测试",
            request_id="r-code",
            tier_preference="auto",
        )
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.45, f"Router blocked for {elapsed:.2f}s instead of async dispatch")

        # 2. Immediately chat with Router while background worker is still running!
        t1 = time.monotonic()
        server.handle_line("你好", request_id="r-chat")
        chat_elapsed = time.monotonic() - t1
        self.assertLess(chat_elapsed, 0.45)

        # Wait briefly for async relay effects to flush into _events
        deadline_ack = time.monotonic() + 2.0
        while time.monotonic() < deadline_ack:
            if any(e["kind"] == "ack" for e in server._events) and any(e["kind"] == "router" for e in server._events):
                break
            time.sleep(0.02)
        # Verify visible routing badge in ack & persisted tier/model
        acks = [e["text"] for e in server._events if e["kind"] == "ack"]
        self.assertTrue(any("L3 强力" in a and "DeepSeek-V4-Pro" in a for a in acks), acks)
        router_msgs = [e["text"] for e in server._events if e["kind"] == "router"]
        self.assertTrue(any("随时可以聊" in m for m in router_msgs), router_msgs)

        # Wait for background worker to finish and verify env propagation
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if server._engine.get("task-0001").state == engine_mod.COMPLETED:
                break
            time.sleep(0.05)
        task = server._engine.get("task-0001")
        self.assertEqual(task.state, engine_mod.COMPLETED)
        self.assertEqual(task.tier, "pro")
        self.assertEqual(task.model, "deepseek-ai/DeepSeek-V4-Pro")
        self.assertIn("tier=pro", task.result)
        self.assertIn("model=deepseek-ai/DeepSeek-V4-Pro", task.result)

        # SQL search by tier:pro finds it immediately
        found = self.store.search_tasks("tier:pro 重构")
        self.assertEqual([t["id"] for t in found], ["task-0001"])

    def test_conversational_router_cuts_off_running_background_worker(self):
        # Slow worker that sleeps 10s unless killed
        slow_py = _write_worker_script(
            self.tmp,
            "slow_worker.py",
            "import time\nprint('STARTED', flush=True)\ntime.sleep(10)\nprint('SHOULD_NOT_FINISH', flush=True)\n",
        )
        server._adapter = adapters.PiAdapter(cli=slow_py, timeout=20.0, stop_grace=0.5)
        eff = Effects(worker_per_kind=1, store=self.store)
        server._effects = eff
        eff.handle("launch", make_launch_effect(server._engine, server.launch_worker))
        eff.handle("relay", lambda p: server.append_event(p.get("kind") or "router", p["text"], request_id=p.get("request_id")))
        eff.start()
        self.addCleanup(eff.close)

        # Test via LLM tool loop with kind="stop" and ticket_id="latest"
        def stop_tool_chat(messages, tools):
            if messages[-1]["role"] == "tool":
                return {"content": "", "tool_calls": []}
            last_user = messages[-1]["content"]
            if "停掉" in last_user:
                return {
                    "content": "",
                    "tool_calls": [
                        {"id": "s1", "function": {"name": "orchestrator_route", "arguments": '{"decisions":[{"kind":"stop","trigger_id":"r-stop","ticket_id":"latest","reason":"user requested stop"}]}'}}
                    ],
                }
            return {
                "content": "",
                "tool_calls": [
                    {"id": "a1", "function": {"name": "orchestrator_route", "arguments": '{"decisions":[{"kind":"accept","trigger_id":"r-slow","title":"长时间扫描","tier":"standard","acknowledgement":"收到，后台开始扫描。"}]}'}}
                ],
            }

        server._router_llm = router_llm_mod.RouterLLM(tool_chat_fn=stop_tool_chat)
        server.handle_line("帮我做一次全量历史数据扫描", request_id="r-slow")

        # Wait until worker is genuinely running
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if server._engine.get("task-0001").state == engine_mod.RUNNING and "task-0001" in server._adapter._running:
                break
            time.sleep(0.05)
        self.assertEqual(server._engine.get("task-0001").state, engine_mod.RUNNING)

        # User tells Router in natural language to cut off the worker!
        t_stop = time.monotonic()
        server.handle_line("把刚才那个正在跑的任务停掉", request_id="r-stop")
        self.assertLess(time.monotonic() - t_stop, 2.5)
        self.assertEqual(server._engine.get("task-0001").state, engine_mod.STOPPED)
        # Ensure late output never overwrites stopped state
        time.sleep(0.2)
        self.assertEqual(server._engine.get("task-0001").state, engine_mod.STOPPED)
        self.assertNotIn("SHOULD_NOT_FINISH", server._engine.get("task-0001").result)


if __name__ == "__main__":
    unittest.main()
