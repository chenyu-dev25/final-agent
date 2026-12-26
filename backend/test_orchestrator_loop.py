"""Deterministic tests for the native orchestrator_* tool loop and server integration."""
from __future__ import annotations

import json
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import adapters
import runtime_policy
import server
from engine import COMPLETED, FAILED, INTERRUPTED, RUNNING, STOPPED, Engine
from orchestrator_tools import DSH_TOOL_HOST_PROTOCOL, ORCHESTRATOR_TOOLS, OrchestratorHost
from prompt_settings import PromptSettings
from router_llm import RouterLLM
from state_store import StateStore


def _tool_call(call_id: str, name: str, args: dict | str) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": args if isinstance(args, str) else json.dumps(args, ensure_ascii=False),
        },
    }


class OrchestratorToolLoopTests(unittest.TestCase):
    def test_prompt_settings_and_six_tools_passed_to_model(self):
        tmp = tempfile.mkdtemp(prefix="fa-orch-prompt-")
        store = StateStore(Path(tmp) / "state.sqlite3")
        ps = PromptSettings(store)
        ps.save(0, {"communication": "ORCH_RULE_ALPHA"})
        seen: list[tuple[list[dict], list[dict]]] = []

        def fake_tool_chat(messages, tools):
            seen.append((messages, tools))
            return {"content": "收到。", "tool_calls": []}

        llm = RouterLLM(tool_chat_fn=fake_tool_chat, prompt_source=ps.current_main)
        outcome = llm.orchestrate("你好", lambda n, a: {"ok": True})
        self.assertTrue(outcome.ok)
        self.assertEqual(len(seen), 1)
        system = seen[0][0][0]["content"]
        tool_names = [t["function"]["name"] for t in seen[0][1]]
        self.assertIn("ORCH_RULE_ALPHA", system)
        self.assertIn(DSH_TOOL_HOST_PROTOCOL, system)
        self.assertNotIn("does NOT run a native DSH session/tool loop", system)
        self.assertEqual(
            tool_names,
            [
                "orchestrator_read",
                "orchestrator_route",
                "orchestrator_reply",
                "orchestrator_ticket_note",
                "orchestrator_ticket_request_status",
                "orchestrator_ticket_retry",
            ],
        )
        store.close()

    def test_multi_step_read_then_reply_and_malformed_json_recovery(self):
        engine = Engine()
        t1 = engine.create("整理发票")
        engine.mark_running(t1.id)
        launched: list[str] = []
        relays: list[tuple[str, str, str | None]] = []

        host = OrchestratorHost(
            engine=engine,
            enqueue_launch=launched.append,
            relay_fn=lambda text, kind="router", request_id=None: relays.append((kind, text, request_id)),
            emit_delivery_fn=lambda *a: None,
            stop_fn=lambda tid, rid=None: STOPPED,
            current_trigger_id="req-q1",
            current_text="发票那个任务现在啥状态？",
            live_output={t1.id: (0, "正在读取第 3 张发票...")},
        )

        step_calls = [0]

        def fake_tool_chat(messages, tools):
            step_calls[0] += 1
            if step_calls[0] == 1:
                return {"content": "", "tool_calls": [_tool_call("c1", "orchestrator_read", "{bad json")]}
            if step_calls[0] == 2:
                # Model sees parse error and corrects arguments
                last_tool = json.loads(messages[-1]["content"])
                self.assertIn("invalid JSON", last_tool["error"])
                return {"content": "", "tool_calls": [_tool_call("c2", "orchestrator_read", {"resource": "task_output", "ticket_id": t1.id})]}
            if step_calls[0] == 3:
                tool_data = json.loads(messages[-1]["content"])
                self.assertIn("第 3 张发票", tool_data["live_output_tail"])
                return {
                    "content": "",
                    "tool_calls": [
                        _tool_call(
                            "c3",
                            "orchestrator_reply",
                            {"purpose": "answer", "trigger_id": "req-q1", "text": "正在读取第 3 张发票。"},
                        )
                    ],
                }
            self.fail("A successful answer must end the turn without another model request")

        llm = RouterLLM(tool_chat_fn=fake_tool_chat)
        outcome = llm.orchestrate("用户问进展", host.execute)
        self.assertTrue(outcome.ok)
        self.assertEqual(step_calls[0], 3)
        self.assertEqual(outcome.steps, step_calls[0])
        self.assertEqual(outcome.final_text, "")
        self.assertEqual(relays, [("router", "正在读取第 3 张发票。", "req-q1")])
        self.assertEqual(launched, [])

    def test_route_accept_idempotent_and_explicit_new_task_guard(self):
        engine = Engine()
        old = engine.create("写周报")
        launched: list[str] = []
        relays: list[tuple[str, str, str | None]] = []

        host = OrchestratorHost(
            engine=engine,
            enqueue_launch=launched.append,
            relay_fn=lambda text, kind="router", request_id=None: relays.append((kind, text, request_id)),
            emit_delivery_fn=lambda *a: None,
            stop_fn=lambda tid, rid=None: STOPPED,
            current_trigger_id="req-new",
            current_text="另起一个新任务：检查合同",
        )
        # Model tries attach first -> refused by NEW_TASK_REQUEST guard
        r1 = host.execute("orchestrator_route", {
            "decisions": [{"kind": "attach", "trigger_id": "req-new", "ticket_id": old.id}]
        })
        self.assertIn("refused", r1["results"][0])
        self.assertEqual(old.appends, [])

        # Model then calls accept -> creates task-0002 and emits ack
        r2 = host.execute("orchestrator_route", {
            "decisions": [{
                "kind": "accept",
                "trigger_id": "req-new",
                "title": "检查合同",
                "acknowledgement": "收到，马上帮你检查合同。",
            }]
        })
        new_id = r2["results"][0]["ticket_id"]
        self.assertNotEqual(new_id, old.id)
        self.assertEqual(launched, [new_id])
        self.assertEqual(relays, [("ack", "收到，马上帮你检查合同。", "req-new")])

        # Duplicate accept for the same trigger_id is idempotent
        r3 = host.execute("orchestrator_route", {
            "decisions": [{
                "kind": "accept",
                "trigger_id": "req-new",
                "title": "检查合同",
                "acknowledgement": "收到，马上帮你检查合同。",
            }]
        })
        self.assertEqual(r3["results"][0]["ticket_id"], new_id)
        self.assertEqual(len(launched), 1)

    def test_one_ack_no_uncommitted_text_or_repeated_answer(self):
        sent, launched, deltas = [], [], []
        host = OrchestratorHost(
            engine=Engine(), enqueue_launch=launched.append,
            relay_fn=lambda *args: sent.append(args),
            emit_delivery_fn=lambda *args: None, stop_fn=lambda *args: None,
            current_trigger_id="q", current_text="请生成表格",
        )
        calls = [
            _tool_call("a", "orchestrator_route", {"decisions": [
                {"kind": "accept", "trigger_id": "q", "acknowledgement": "I will route this.已经开始。"}]}),
            _tool_call("b", "orchestrator_reply", {"purpose": "answer", "text": "重复确认"}),
        ]
        router = RouterLLM(tool_chat_fn=lambda *_: {})
        def model(messages, tools, on_delta):
            if on_delta:
                on_delta("uncommitted")
            return {"content": "uncommitted", "tool_calls": calls}
        router._chat_messages = model
        outcome = router.orchestrate("生成表格", host.execute, on_delta=deltas.append)
        self.assertTrue(outcome.ok)
        self.assertEqual((outcome.steps, len(launched), len(sent)), (1, 1, 1))
        self.assertEqual(sent[0][1:], ("ack", "q"))
        self.assertNotIn("I will", sent[0][0])
        self.assertEqual(deltas, [])

    def test_dispatch_ends_turn_without_second_confirmation(self):
        route = _tool_call("a", "orchestrator_route", {"decisions": [{"kind": "accept"}]})
        router = RouterLLM(tool_chat_fn=lambda *_: {"tool_calls": [route]})
        outcome = router.orchestrate("做表格", lambda *_: {"results": [{"decision": "accept"}]})
        self.assertEqual((outcome.ok, outcome.steps, outcome.final_text), (True, 1, ""))

    def test_delivery_separates_evidence_and_limits_without_editing_agent(self):
        engine = Engine()
        task = engine.create("核实状态")
        engine.mark_running(task.id)
        engine.report(task.id, True, "完整原文")
        delivered = []
        host = OrchestratorHost(engine=engine, enqueue_launch=lambda *_: None,
            relay_fn=lambda *_: None, emit_delivery_fn=lambda *args: delivered.append(args),
            stop_fn=lambda *_: None)
        host.execute("orchestrator_reply", dict(purpose="result", ticket_id=task.id,
            text="<think>internal</think>仍有积压", evidence="队列有 3 条", limitation="原因未知"))
        self.assertEqual(delivered[0][2], "仍有积压\n\n**依据**　队列有 3 条\n\n**限制**　原因未知")
        self.assertEqual(engine.get(task.id).result, "完整原文")

    def test_reply_result_gate_and_dedupe(self):
        engine = Engine()
        t = engine.create("生成报表")
        engine.mark_running(t.id)
        deliveries: list[tuple] = []

        host = OrchestratorHost(
            engine=engine,
            enqueue_launch=lambda tid: None,
            relay_fn=lambda *a, **k: None,
            emit_delivery_fn=lambda *args: deliveries.append(args),
            stop_fn=lambda tid, rid=None: STOPPED,
        )
        # Running task cannot send purpose=result
        blocked = host.execute("orchestrator_reply", {
            "purpose": "result",
            "ticket_id": t.id,
            "text": "还在跑呢",
        })
        self.assertIn("refused", blocked)
        self.assertEqual(deliveries, [])

        # Complete the task -> delivery succeeds once, duplicate call is deduped
        engine.report(t.id, True, "已生成 report.csv")
        ok_res = host.execute("orchestrator_reply", {
            "purpose": "result",
            "ticket_id": t.id,
            "text": "任务已完成：已生成 `report.csv`。",
        })
        self.assertEqual(ok_res["status"], "delivered")
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0][2], "已生成 `report.csv`。")  # prefix stripped

        dup_res = host.execute("orchestrator_reply", {
            "purpose": "result",
            "ticket_id": t.id,
            "text": "再发一次",
        })
        self.assertEqual(dup_res["status"], "already_delivered")
        self.assertEqual(len(deliveries), 1)

    def test_note_and_retry_respect_task_states(self):
        # This test needs an enabled Pi regardless of the developer's local settings.
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        policy_root = patch.object(runtime_policy, "_root", return_value=Path(folder.name))
        policy_root.start()
        self.addCleanup(policy_root.stop)
        engine = Engine()
        t_run = engine.create("跑脚本")
        engine.mark_running(t_run.id)
        t_stop = engine.create("被停掉的")
        engine.stop(t_stop.id)
        t_int = engine.create("重启中断的")
        t_int.state = INTERRUPTED
        launched: list[str] = []

        host = OrchestratorHost(
            engine=engine,
            enqueue_launch=launched.append,
            relay_fn=lambda *a, **k: None,
            emit_delivery_fn=lambda *a: None,
            stop_fn=lambda tid, rid=None: STOPPED,
            current_trigger_id="req-x",
        )
        note_ok = host.execute("orchestrator_ticket_note", {"ticket_id": t_run.id, "text": "优先导出 CSV"})
        self.assertEqual(note_ok["status"], "noted")
        self.assertEqual(engine.get(t_run.id).appends, ["补充信息：优先导出 CSV"])

        retry_refused = host.execute("orchestrator_ticket_retry", {"ticket_id": t_stop.id})
        self.assertIn("refused", retry_refused)

        retry_ok = host.execute("orchestrator_ticket_retry", {"ticket_id": t_int.id})
        self.assertEqual(retry_ok["status"], "retried")
        self.assertEqual(launched, [t_int.id])


class ServerUnifiedLoopIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.saved = (
            server._engine,
            server._adapter,
            server._router_llm,
            server._effects,
            server._input_q,
        )
        self.saved_events = list(server._events)
        self.saved_seq = server._event_seq
        self.saved_out = os.environ.get("FA_OUT_DIR")

        self.tmp = tempfile.TemporaryDirectory()
        os.environ["FA_OUT_DIR"] = self.tmp.name
        self.fake_pi = Path(self.tmp.name) / "fake_pi.py"
        self.fake_pi.write_text(
            "#!" + sys.executable + "\n"
            "import os\n"
            "with open(os.path.join(os.getcwd(), 'out.txt'), 'w', encoding='utf-8') as f:\n"
            "    f.write('hello')\n"
            "print('created out.txt', flush=True)\n",
            encoding="utf-8",
        )
        os.chmod(self.fake_pi, 0o700)

        server._engine = Engine()
        server._adapter = adapters.PiAdapter(cli=str(self.fake_pi), timeout=10.0)
        server._effects = server.Effects()
        server._effects.handle("launch", server.make_launch_effect(server._engine, server.launch_worker))
        server._effects.handle(
            "relay",
            lambda p: server.append_event(p.get("kind") or "router", p["text"], request_id=p.get("request_id")),
        )
        server._effects.start()
        server._input_q = queue.Queue()
        server._events.clear()
        server._event_seq = 0
        server._live_output.clear()

    def tearDown(self):
        server._input_q.put(None)
        deadline = time.time() + 3
        while server._router_loop_running.is_set() and time.time() < deadline:
            time.sleep(0.05)
        server._engine, server._adapter, server._router_llm, server._effects, server._input_q = self.saved
        server._events.clear()
        server._events.extend(self.saved_events)
        server._event_seq = self.saved_seq
        if self.saved_out is None:
            os.environ.pop("FA_OUT_DIR", None)
        else:
            os.environ["FA_OUT_DIR"] = self.saved_out
        self.tmp.cleanup()

    def test_router_loop_handles_user_message_and_worker_report_with_tools(self):
        seen_events: list[str] = []
        report_inputs = []

        def fake_tool_chat(messages, tools):
            last = messages[-1]
            if last["role"] == "user":
                prompt = last["content"]
                if "user_message" in prompt:
                    seen_events.append("user_message")
                    host = server.platform.system()
                    self.assertIn(f"FA 宿主系统：{'macOS' if host == 'Darwin' else host}", prompt)
                    route, = [tool["function"] for tool in tools if tool["function"]["name"] == "orchestrator_route"]
                    fields = route["parameters"]["properties"]["decisions"]["items"]["properties"]
                    self.assertEqual(fields["tier"]["enum"], ["fast", "standard", "pro", "flagship"])
                    return {
                        "content": "",
                        "tool_calls": [
                            _tool_call(
                                "tc-route",
                                "orchestrator_route",
                                {
                                    "decisions": [
                                        {
                                            "kind": "accept",
                                            "trigger_id": "req-e2e",
                                            "title": "生成 out.txt",
                                            "acknowledgement": "收到，马上生成 out.txt。",
                                        }
                                    ]
                                },
                            )
                        ],
                    }
                if "worker_report" in prompt:
                    seen_events.append("worker_report")
                    report_inputs.append(str(messages))
                    return {
                        "content": "",
                        "tool_calls": [
                            _tool_call(
                                "tc-reply",
                                "orchestrator_reply",
                                {
                                    "purpose": "result",
                                    "ticket_id": "task-0001",
                                    "text": "已生成 `out.txt`。",
                                },
                            )
                        ],
                    }
            return {"content": "", "tool_calls": []}

        server.append_event("router", "unrelated-earlier-delivery", request_id="old")
        server._router_llm = RouterLLM(tool_chat_fn=fake_tool_chat)
        t = threading.Thread(target=server.router_loop, daemon=True)
        t.start()
        deadline = time.time() + 5
        while not server._router_loop_running.is_set() and time.time() < deadline:
            time.sleep(0.02)

        server._input_q.put({"type": "user_message", "text": "创建 out.txt", "__request_id__": "req-e2e"})

        delivery = None
        deadline = time.time() + 10
        while time.time() < deadline:
            with server._events_lock:
                deliveries = [e for e in server._events if e["kind"] == "delivery"]
            if deliveries:
                delivery = json.loads(deliveries[-1]["text"])
                break
            time.sleep(0.05)

        self.assertIsNotNone(delivery, "expected delivery event from unified orchestrator loop")
        self.assertEqual(seen_events, ["user_message", "worker_report"])
        self.assertNotIn("unrelated-earlier-delivery", report_inputs[0])
        self.assertEqual(delivery["task_id"], "task-0001")
        self.assertEqual(delivery["source"], "model")
        self.assertEqual(delivery["text"], "已生成 `out.txt`。")
        self.assertEqual([a["name"] for a in delivery["artifacts"]], ["out.txt"])

        with server._events_lock:
            acks = [e for e in server._events if e["kind"] == "ack"]
        self.assertEqual(len(acks), 1)
        self.assertTrue(acks[0]["text"].startswith("收到，马上生成 out.txt。"), acks[0]["text"])
        self.assertEqual(acks[0]["request_id"], "req-e2e")


if __name__ == "__main__":
    unittest.main()
