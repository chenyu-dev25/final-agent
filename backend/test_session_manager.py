"""Offline contract between the Router, task history and native workers."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import adapters
import agent_sessions
import server
from engine import Engine, RUNNING, STOPPED, FAILED, INTERRUPTED
from orchestrator_tools import OrchestratorHost, DSH_TOOL_HOST_PROTOCOL, ORCHESTRATOR_TOOLS


class WorkerSessions(unittest.TestCase):
    def setUp(self):
        self.engine = Engine()
        self.launched = []
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.logs = self.root / "logs"
        self.logs.mkdir()
        self.sid = "fedcba98-7654-4321-8765-123456789abc"
        self.link = "codex://threads/" + self.sid
        self.enterContext(patch.object(agent_sessions, "_agent_roots",
                                      return_value=[("codex", "Codex", [self.logs])]))

    def host(self, text="继续修改", trigger="one", **kw):
        return OrchestratorHost(engine=self.engine, enqueue_launch=self.launched.append,
                                relay_fn=Mock(), emit_delivery_fn=Mock(), stop_fn=Mock(),
                                current_trigger_id=trigger, current_text=text, **kw)

    def route(self, host, kind, **kw):
        result = host.execute("orchestrator_route", {"decisions": [{"kind": kind, **kw}]})
        self.assertIn("results", result)
        return result["results"][0]

    def log(self, name="rollout", declared=None):
        path = self.logs / (name + "-" + self.sid + ".jsonl")
        path.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": declared or self.sid, "cwd": str(self.root)}}) + "\n")
        return path

    def test_schema_and_read_only_lookup(self):
        self.assertIn("session-manager", DSH_TOOL_HOST_PROTOCOL)
        self.assertEqual(len(ORCHESTRATOR_TOOLS), 6)
        task = self.engine.create("验证周报")
        host = self.host("周报进展如何")
        result = host.execute("orchestrator_read", {"resource": "task_sessions", "query": "周报"})
        self.assertEqual(result["sessions"][0]["ticket_id"], task.id)
        self.assertFalse(self.launched)
        host.bind_report(task)
        self.assertIn("refused", host.execute("orchestrator_route", {"decisions": [{"kind": "fork"}]}))

    def test_codex_index_selects_only_a_confirmed_duplicate(self):
        import sqlite3
        from contextlib import closing
        self.log("previous")
        active = self.log("active")
        index = self.root / ".codex" / "state_5.sqlite"
        index.parent.mkdir()
        with patch.object(Path, "home", return_value=self.root), closing(sqlite3.connect(index)) as db:
            db.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT)")
            db.execute("INSERT INTO threads VALUES (?, ?)", (self.sid, str(active)))
            db.commit()
            self.assertEqual(agent_sessions.find_session_file(self.link)[2], active)
            db.execute("UPDATE threads SET rollout_path=?", (str(self.root / "other.jsonl"),))
            db.commit()
            self.assertIsNone(agent_sessions.find_session_file(self.link))

    def test_exact_id_duplicate_and_metadata_mismatch(self):
        self.log(declared="different")
        self.assertIsNone(agent_sessions.find_session_file(self.link))
        self.assertEqual(agent_sessions.search_sessions(self.link)["total_matched"], 0)
        self.log()
        self.assertIsNone(agent_sessions.find_session_file(self.link, agent="claude"))
        self.assertIsNone(agent_sessions.find_session_file(self.sid[:8]))
        self.log("duplicate")
        self.assertIsNone(agent_sessions.find_session_file(self.link))

    def test_external_ref_requires_current_user_and_compatible_runtime(self):
        self.log()
        for text in ("继续做", "查看 " + self.link, "不要继续 " + self.link, "继续 " + self.sid + "-other"):
            with self.subTest(text=text):
                self.assertIn("refused", self.route(self.host(text), "resume", session_id=self.sid))
        host = self.host("继续 " + self.link, runtime_selector=lambda *_: "pi")
        self.assertIn("refused", self.route(host, "resume", session_id=self.link))
        self.assertIn("refused", self.route(host, "resume", trigger_id="other", session_id=self.link))
        self.assertFalse(self.engine.snapshot())
        self.assertFalse(self.launched)

    def test_native_resume_duplicate_queued_followup_and_restart(self):
        self.log()
        host = self.host("接着做 " + self.link)
        result = self.route(host, "resume", session_id=self.link)
        t = self.engine.get(result["ticket_id"])
        self.assertEqual((t.runtime, t.external["native_id"], t.workspace), ("codex", self.sid, str(self.root)))
        self.route(host, "resume", session_id=self.link)
        self.assertEqual(t.appends, [])
        self.route(self.host("继续，补单测", "two"), "attach", ticket_id=t.id)
        self.assertEqual(self.launched, [t.id])
        self.assertEqual(t.appends, ["继续，补单测"])
        self.engine.report(t.id, True, "第一版", artifacts=[])
        self.engine.claim_round(t.id)
        self.engine.report(t.id, True, "第二版", artifacts=[])
        self.route(self.host("归档", "three"), "archive", ticket_id=t.id)
        restored = Engine()
        restored._restore(json.loads(json.dumps([vars(t)])))
        self.engine = restored
        self.assertTrue(restored.session_index(query=self.sid)[0]["archived"])
        self.route(self.host("继续 " + self.link, "four"), "resume", session_id=self.sid)
        self.assertEqual(self.launched, [t.id, t.id])
        self.assertFalse(restored.get(t.id).archived)
        self.assertEqual(restored.get(t.id).session_id, t.session_id)
        self.assertEqual(len(restored.snapshot()), 1)

    def test_fork_has_separate_workspace_session_and_history(self):
        t = self.engine.create("项目方案", workspace=str(self.root))
        self.engine.report(t.id, True, "使用版本一")
        host = self.host("分两个分支尝试")
        for note in ("英文版", "英文版", "精简版"):
            self.route(host, "fork", ticket_id=t.id, note=note)
        rows = self.engine.session_index(ticket_id=t.id)
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({r["session_id"] for r in rows}), 3)
        self.assertEqual(len(self.launched), 2)
        for tid in self.launched:
            child = self.engine.get(tid)
            self.assertEqual((child.parent_id, child.parent_round, child.workspace), (t.id, 1, ""))
            self.assertIn("使用版本一", child.text)
        self.assertEqual(t.result, "使用版本一")
        self.assertEqual(t.appends, [])

    def test_restart_interrupt_and_stopped_session(self):
        task = self.engine.create("工作")
        self.assertIn("refused", self.route(self.host("归档"), "archive", ticket_id=task.id))
        restored = Engine()
        restored._restore([vars(task)])
        self.engine = restored
        self.assertEqual(restored.get(task.id).state, INTERRUPTED)
        self.assertFalse(self.launched)
        self.route(self.host(), "attach", ticket_id=task.id)
        self.assertEqual(self.launched, [task.id])
        restored.stop(task.id)
        self.assertEqual(restored.get(task.id).state, STOPPED)
        self.assertIn("refused", self.route(self.host(), "attach", ticket_id=task.id))
        self.assertEqual(self.launched, [task.id])

    def test_stale_worker_cannot_deliver_after_switch(self):
        task = self.engine.create("工作", workspace=str(self.root))
        old = task.session_id
        self.engine.append(task.id, "保留追加")
        def switch(*args, **kwargs):
            self.engine.switch_runtime(task.id, "codex", "交接")
            kwargs["on_delta"]("旧回复")
            return adapters.PiResult(True, "旧结果")
        with patch.multiple(server, _engine=self.engine, _adapter=Mock(run=switch),
                            _live_output={}, append_event=Mock(), handle_worker_report=Mock()):
            self.assertFalse(server._run_one_round(task.id, task.text, 0, "one"))
            server.append_event.assert_not_called()
            server.handle_worker_report.assert_not_called()
        self.assertIsNone(self.engine.report(task.id, True, "stale", session_id=old))
        self.assertEqual((task.state, task.appends, task.round_reports), (RUNNING, ["交接", "保留追加"], {}))

    def test_external_binding_rechecked_before_each_run(self):
        path = self.log()
        result = self.route(self.host("继续 " + self.link), "resume", session_id=self.link)
        task = self.engine.get(result["ticket_id"])
        adapter = Mock()
        adapter.run.return_value = adapters.PiResult(True, "ok")
        with patch.multiple(server, _engine=self.engine, _adapter=adapter, _live_output={},
                            handle_worker_report=Mock(), _state_store=None):
            server._run_one_round(task.id, "继续", 0, "one")
            self.assertEqual(adapter.run.call_args.kwargs["native_session"], self.sid)
            self.engine.append(task.id, "补充")
            path.unlink()
            server._run_one_round(task.id, self.engine.claim_round(task.id), 1, "two")
            adapter.run.assert_called_once()
            self.assertEqual(task.state, FAILED)
            self.assertEqual(task.artifacts(), [])

    def test_identity_mismatch_and_binding_failure(self):
        binary = self.root / "fake"
        with patch.object(adapters, "resolve_runtime_bin", return_value=str(binary)):
            adapter = adapters.PiAdapter(timeout=5)
            for rt, event in (("codex", {"type":"thread.started","thread_id":"wrong"}),
                              ("claude", {"type":"system","subtype":"init","session_id":"wrong"}),
                              ("pi", {"type":"session","id":"wrong"})):
                binary.write_text("#!/bin/sh\necho '" + json.dumps(event) + "'\necho stale\n")
                binary.chmod(0o700)
                with self.subTest(rt=rt):
                    result = adapter.run("hi", "fa-id", str(self.root), runtime=rt, native_session=self.sid)
                    self.assertFalse(result.ok)
                    self.assertIn("不一致", result.output)
                    if rt != "pi":
                        result = adapter.run("hi", "fa-id", str(self.root), runtime=rt,
                                             on_session=Mock(side_effect=ValueError()))
                        self.assertFalse(result.ok)
                        self.assertIn("绑定", result.output)
            argv = adapter._command("hi", "fa-id", str(self.root), runtime="pi", pi_session_file=str(self.log()))
            self.assertEqual(argv[argv.index("--session")+1], str(self.log()))
            self.assertNotIn("--session-id", argv)

    def test_bound_native_resume_by_id_and_queued_turn(self):
        store = Mock()
        store.load_tasks.return_value = []
        self.engine = Engine(store=store)
        task = self.engine.create("重构", runtime="claude")
        store.runtime_bindings.return_value = {(task.session_id, "claude"): self.sid}
        host = self.host("继续 claude://sessions/" + self.sid)
        response = self.route(host, "resume", session_id=self.sid)
        self.assertEqual(response["ticket_id"], task.id)
        self.assertEqual(len(task.appends), 1)
        self.assertFalse(self.launched)
        self.assertEqual(len(self.engine.snapshot()), 1)

    def test_resolve_local_formats_and_reject_cwd_spoof(self):
        for agent, record, runtime in (
            ("claude_code", {"sessionId": self.sid, "cwd": str(self.root)}, "claude"),
            ("pi", {"type": "session", "id": self.sid, "cwd": str(self.root)}, "pi"),
            ("dsh", {"record": {"id": self.sid, "cwd": str(self.root)}}, "dsh"),
        ):
            folder = self.logs / agent / "sessions"
            folder.mkdir(parents=True)
            path = folder / (self.sid + (".json" if agent == "dsh" else ".jsonl"))
            path.write_text(json.dumps(record))
            roots = [(agent, agent, [folder.parent])]
            with self.subTest(agent=agent), patch.object(agent_sessions, "_agent_roots", return_value=roots):
                source = agent_sessions.native_source(self.sid, runtime)
                self.assertEqual((source["runtime"], source["file"]), (runtime, str(path)))
                host = self.host("继续 " + self.sid)
                result = self.route(host, "resume", session_id=self.sid, agent=agent, workspace=str(self.logs))
                self.assertIn("refused", result)
        self.assertFalse(self.launched)

    def test_switch_before_old_worker_starts_keeps_handoff(self):
        t = self.engine.create("做周报", runtime="pi", workspace=str(self.root))
        old_sid = t.session_id
        self.engine.switch_runtime(t.id, "codex", "交接周报")
        with patch.multiple(server, _engine=self.engine, _adapter=Mock(), _effects=Mock()):
            server.run_task_rounds(t.id, old_sid)
            self.assertIsNone(self.engine.claim_round(t.id, session_id=old_sid))
            self.assertFalse(server._run_one_round(t.id, "旧请求", 0, None))
            server._adapter.run.assert_not_called()
            self.assertEqual(self.engine.claim_round(t.id, session_id=t.session_id), "交接周报")

    def test_binding_conflicts_fail_without_replacing_existing_id(self):
        from state_store import StateStore
        store = object.__new__(StateStore)
        store._db = Mock()
        for row in [("first", "other"), ("other", "native")]:
            store._db.execute.return_value.fetchall.return_value = [row]
            with self.assertRaises(ValueError):
                store._bind_locked("first", "codex", "native")
        store._db.execute.return_value.fetchall.return_value = [("first", "native")]
        store._bind_locked("first", "codex", "native")
        self.assertTrue(all("SELECT " in call.args[0] for call in store._db.execute.call_args_list))

    def test_pi_followup_uses_original_file_or_stops_before_launch(self):
        task = self.engine.create("整理文档", runtime="pi", workspace=str(self.root))
        folder = self.root / "sessions"
        folder.mkdir()
        path = folder / ("date_" + task.session_id + ".jsonl")
        path.write_text(json.dumps({"type": "session", "id": task.session_id, "cwd": str(self.root)}))
        adapter = adapters.PiAdapter()
        with patch.multiple(server, _engine=self.engine, _adapter=adapter, _live_output={},
                            _active_timers={}, _latest_timing={},
                            handle_worker_report=Mock(), _state_store=None), patch.object(
                adapter, "run", return_value=adapters.PiResult(True, "ok")) as run:
            server._run_one_round(task.id, "整理文档", 0, "one")
            self.assertNotIn("pi_session_file", run.call_args.kwargs)
            self.engine.append(task.id, "补充")
            server._run_one_round(task.id, self.engine.claim_round(task.id), 1, "two")
            self.assertEqual(run.call_args.kwargs["pi_session_file"], str(path))
            path.unlink()
            self.engine.append(task.id, "继续")
            server._run_one_round(task.id, self.engine.claim_round(task.id), 2, "three")
            self.assertEqual(task.state, FAILED)
            self.assertIn("原 Pi 会话文件", task.error)
            self.assertEqual(run.call_count, 2)
