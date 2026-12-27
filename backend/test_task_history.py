"""FA integration contracts, isolated SQLite and local stub workers only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import agent_sessions
import adapters
import branch_recall
import inbox_policy
import server
import task_history
from engine import Engine, COMPLETED
from state_store import StateStore


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = self.enterContext(closing(StateStore(self.root / "state.sqlite")))
        self.engine = Engine(store=self.store)
        self.enterContext(patch.multiple(server, _engine=self.engine, _events=[], _event_seq=0,
                          _active_timers={}, _latest_timing={},
                          _state_store=self.store, _portrait=None, _router_llm=None, _effects=Mock(),
                          _adapter=Mock(), _live_output={}, _shutting_down=threading.Event(),
                          _router_loop_running=threading.Event()))
        self.enterContext(patch.object(server, "_get_memory", return_value=Mock()))
        self.enterContext(patch.object(agent_sessions, "_agent_roots", return_value=[]))
        self.enterContext(patch.object(server.runtime_policy, "allowed", return_value=True))
        self.enterContext(patch.object(task_history.provider_config, "load_provider_config", return_value=None))

    def test_delivery_tracks_the_worker_of_each_round_after_handoff_and_restart(self):
        task = self.engine.create("第一问", runtime="pi", model="planned")
        self.engine.report(task.id, True, "第一答", artifacts=[], actual_model="original")
        # Legacy deliveries have no worker metadata. Keep the stored event unchanged.
        old = json.dumps(dict(task_id=task.id, round=0, text="第一答"))
        server.append_event("delivery", old)
        self.engine.switch_runtime(task.id, "codex", "继续处理", request_id="follow")
        self.engine.claim_round(task.id)
        self.engine.report(task.id, True, "第二答", artifacts=[], actual_model="second")
        server.emit_delivery(task.id, True, "第二答", "model", round_no=1)
        server._engine = Engine(store=self.store)
        server._events[:] = self.store.load_events()
        server._recover_deliveries()
        first, second = [json.loads(e["text"]) for e in server._events if e["kind"] == "delivery"]
        self.assertEqual(first["execution"], dict(runtime="pi", model="planned", actual_model="original"))
        self.assertEqual(second["execution"], dict(runtime="codex", model="planned", actual_model="second"))
        self.assertNotIn("reply_draft", second)
        self.assertEqual(self.store.load_events()[0]["text"], old)

    def test_worker_no_delta_and_oversize_reply_survive_restart(self):
        script = self.root / "worker.py"
        answer = "第一行\n" + "内容 " * 3000 + "\n末尾 <script>"
        def turn(text):
            return {"type": "message_end", "message": {"role": "assistant", "content": [
                {"type": "text", "text": text}, {"type": "thinking", "thinking": "PRIVATE"}]}}
        messages = [turn("中间进度"), {"type": "tool_execution_start", "toolName": "read"},
                    turn(answer)]
        script.write_text("".join("print(" + repr(json.dumps(row)) + ")\n" for row in messages))
        server._adapter = adapters.PiAdapter(cli=str(script), timeout=6)
        task = self.engine.create("查询记录", "r", workspace=str(self.root))
        self.engine.mark_running(task.id)
        with patch.object(server, "handle_worker_report"):
            server.run_task_rounds(task.id)
        self.assertEqual(task.result, answer)
        server.emit_delivery(task.id, True, "简短摘要", "model")
        self.assertEqual(task.result, answer)
        self.assertIn("supervision", task.verification)
        store = self.enterContext(closing(StateStore(self.root / "state.sqlite")))
        restored = Engine(store=store)
        stream = store.worker_stream(task.id, 0)
        self.assertEqual(stream, "中间进度\n▶ read\n" + answer)
        self.assertEqual(store.worker_stream(task.id, 1), "")
        self.assertNotIn("PRIVATE", stream)
        self.assertNotIn("中间进度", str(store.load_events()))
        self.assertIn("末尾 &lt;script&gt;", task_history.session_html(restored, task.id))
        self.assertEqual(restored.get(task.id).round_reports[0]["output"], answer)

    def test_branch_in_worker_answer_keeps_native_id_and_separate_card(self):
        task = self.engine.create("修复登录", runtime="codex", workspace=str(self.root))
        self.store.bind_runtime_session(task.session_id, "codex", "native-id")
        self.engine.report(task.id, True, "当前分支是 `fix/login`", artifacts=[])
        question = "我今天跑的登录问题，那个分支在哪里？"
        server.handle_line(question, request_id="r-1")
        t = self.engine.snapshot()[-1]
        self.assertEqual(t.runtime, "fa")
        self.engine.mark_running(t.id)
        server.run_task_rounds(t.id)
        self.assertEqual(t.state, COMPLETED)
        self.assertIn("fix/login", t.result)
        saved = Engine(store=self.store)
        view = next(x for x in task_history.task_views(saved) if x["id"] == t.id)
        self.assertEqual(view["sources"][0]["session_id"], "native-id")
        self.assertEqual(view["sources"][0]["url"], "/task-session/" + task.id)
        self.assertEqual(view["request_ids"], ["r-1"])
        self.assertNotIn("fix/login", t.card())
        self.assertNotIn("fix/login", str(server._router_context()))
        self.assertIsNone(saved.append(t.id, "执行另外一项工作"))
        server._adapter.run.assert_not_called()

    def test_parallel_lookups_do_not_mix_and_do_not_invent_results(self):
        barrier = threading.Barrier(2)
        def scan(query, **kwargs):
            barrier.wait(4)
            return []
        tasks = [server._create_lookup("今天的分支在哪", rid) for rid in ("one", "two")]
        with patch.object(branch_recall, "search", side_effect=scan), ThreadPoolExecutor(2) as pool:
            list(pool.map(server.run_task_rounds, [t.id for t in tasks]))
        deliveries = [json.loads(e["text"]) for e in server._events if e["kind"] == "delivery"]
        self.assertCountEqual([d["request_id"] for d in deliveries], ["one", "two"])
        self.assertTrue(all("没找到" in d["text"] and "verification" not in d for d in deliveries))

    def test_localproxy_offline_and_untrusted_address(self):
        with self.assertRaises(ValueError):
            task_history.localproxy_topic("问", {"baseUrl": "http://external.invalid/v1"})
        with patch.object(task_history.provider_config, "load_provider_config",
                          return_value={"preset": "localproxy", "baseUrl": "http://external.invalid/v1"}):
            answer, rows, model = task_history.lookup("今天分支在哪", Mock())
            self.assertIn("LocalProxy 未能", answer)
            self.assertEqual((rows, model), ([], ""))

    def test_untruncated_session_view_only(self):
        f = self.root / "fixture.jsonl"
        data = [dict(type="session_meta", payload=dict(id="fixture"))]
        for n in range(402):
            data.append(dict(type="response_item", payload=dict(type="message", role="assistant",
                             content=("x" * 3500 if n == 401 else "") + str(n))))
        f.write_text("\n".join(json.dumps(d) for d in data))
        with patch.object(agent_sessions, "find_session_file", return_value=("codex", "Codex", f)):
            self.assertEqual(len(agent_sessions.read_session_log("fixture")["turns"]), 24)
            log = agent_sessions.read_session_log("fixture", full_view=True)
            self.assertEqual(len(log["turns"]), 402)
            self.assertEqual(len(log["turns"][-1]["text"]), 3503)

    def test_opt_in_dispatch_respects_scope_and_never_contacts_a_model(self):
        policy = self.enterContext(closing(inbox_policy.InboxPolicy(
            state_path=self.root / "inbox.sqlite", dispatch=server._dispatch_inbox_lookup)))
        jm = Mock()
        self.enterContext(patch.multiple(server, _inbox_policy=policy, _local_inbox_source=jm))
        server._tick_inbox()
        jm.get_config.assert_not_called()
        policy.update_config(dict(enabled=True, rules=[dict(conversationId="g", sender="s")]))
        query = "/查分支 今天下午"
        c = dict(id=1, messageId="m", groupId="g", sender="s", text=query, direct=False,
                 timestamp=time.time() + 1, status="pending", messages=[dict(id="m", sender="s", text=query)])
        jm.get_candidate.return_value = c
        jm.list_candidates.return_value = {"candidates": [c]}
        jm.get_config.return_value = dict(enabled=True, allGroups=True, excludedGroups=["g"])
        server._tick_inbox()
        self.assertIsNone(policy.status(1))
        jm.get_config.return_value["excludedGroups"] = []
        server._tick_inbox()
        server._tick_inbox()
        policy.close()
        self.assertEqual(policy.status(1)["status"], "completed")
        t, = self.engine.snapshot()
        server.run_task_rounds(t.id)
        task_history.provider_config.load_provider_config.assert_not_called()
        jm.mark_confirmed.assert_called_once_with(1, task_id=t.id, runtime="fa")
        self.assertNotIn(query, str(server._events))
