"""Desktop archive contract with the real handler, in-memory requests and a fresh store."""
import io
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import server
from engine import Engine
from state_store import StateStore


class SafeArchiveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = self.enterContext(closing(StateStore(self.root / "state.sqlite3")))
        self.engine = Engine(store=self.store)
        self.enterContext(patch.multiple(server, _engine=self.engine, _state_store=self.store,
            _router_llm=None, _events=[], _event_seq=0, _desk=None, _portrait=None,
            _effects=Mock(), _live_output={}))
        self.enterContext(patch.object(server.threading, "Thread"))
        self.enterContext(patch.object(server.runtime_policy, "allowed", return_value=True))

    def post(self, data, status=200, task_id=None, *, length=None, suffix=""):
        path = f"/api/tasks/{task_id}/archive" if task_id else "/api/tasks/archive-completed"
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        headers = {"Content-Length": str(len(body) if length is None else length)}
        handler = Mock(path=path + suffix, headers=headers, rfile=io.BytesIO(body))
        server.Handler.do_POST(handler)
        handler._json.assert_called_once()
        args = handler._json.call_args.args
        self.assertEqual(args[1] if len(args) > 1 else 200, status, args[0])
        return args[0]

    def create(self):
        return self.engine.create("检查提交", "first", runtime="dsh", workspace=str(self.root))

    def finish(self, ok=True):
        task = self.create()
        return self.engine.report(task.id, ok, "完成" if ok else "timeout after 60s", artifacts=[])

    def test_snapshot_protects_later_round_and_new_completion(self):
        visible, advanced = self.finish(), self.finish()
        snapshot = {"rounds": {visible.id: 0, advanced.id: 0}}
        self.engine.append(advanced.id, "再核对一次", "later")
        self.engine.claim_round(advanced.id)
        self.engine.report(advanced.id, True, "新结论")
        new = self.finish()
        self.assertEqual(self.post({"rounds": {}})["count"], 0)
        self.assertEqual(self.post(snapshot), {"ok": True, "count": 1, "archived_ids": [visible.id]})
        self.assertEqual(self.post(snapshot)["count"], 0)
        restored = Engine(store=self.store)
        self.assertTrue(restored.get(visible.id).archived)
        self.assertFalse(restored.get(advanced.id).archived)
        self.assertFalse(restored.get(new.id).archived)
        self.assertEqual(self.post({"rounds": {advanced.id: 1}})["archived_ids"], [advanced.id])

    def test_same_round_rechecks_review_and_recovery_before_archiving(self):
        task = self.finish()
        snapshot = {"rounds": {task.id: 0}}
        self.engine.record_verification(task.id, 0, {"goal": "blocked"})
        self.assertEqual(self.post(snapshot)["archived_ids"], [])
        self.assertFalse(task.archived)
        self.engine.append(task.id, "继续核对", "second")
        # A restart with pending work preserves the last result but needs recovery.
        server._engine = Engine(store=self.store)
        recovered = server._engine.get(task.id)
        self.assertEqual(recovered.state, "interrupted")
        self.assertEqual(self.post(snapshot)["archived_ids"], [])
        self.assertFalse(recovered.archived)
        self.assertEqual(recovered.round_reports[0]["output"], "完成")

    def test_legacy_desktop_body_keeps_unfinished_failed_and_disputed_tasks(self):
        ready, failed, rejected = self.finish(), self.finish(False), self.finish()
        self.engine.judge(rejected.id, "rejected")
        stopped = self.engine.stop(self.create().id)
        waiting = self.finish()
        self.assertTrue(self.engine.await_answer(waiting.id, 0, "哪个环境？", "需要环境"))
        active = self.engine.mark_running(self.create().id)
        pending = self.create()
        reviews = []
        for reason in ({"goal": "blocked"}, {"verdict": "contradicted"},
                       {"supervision": {"status": "needs_review"}}):
            task = self.finish()
            self.engine.record_verification(task.id, 0, reason)
            reviews.append(task)
        accepted = self.finish()
        self.engine.record_verification(accepted.id, 0, {"goal": "blocked"})
        self.engine.judge(accepted.id, "accepted")
        self.assertCountEqual(self.post({})["archived_ids"], [ready.id, accepted.id])
        for task in [failed, stopped, rejected, waiting, active, pending, *reviews]:
            self.assertFalse(task.archived, task.id)
        # Existing non-desktop callers intentionally include all terminal states.
        self.assertCountEqual(self.engine.archive_completed(),
                              [failed.id, stopped.id, rejected.id, *(t.id for t in reviews)])
        self.assertEqual(self.engine.archive_completed(), [])

    def test_invalid_snapshots_fail_closed_even_with_a_valid_entry(self):
        task = self.finish()
        for data in (b'{', [], "rounds", False, None, {"round": {}}, {"rounds": None},
                     {"rounds": []}, {"rounds": "all"}, {"rounds": 0}):
            with self.subTest(data=data):
                self.post(data, 400)
                self.assertFalse(task.archived)
        for bad in (None, True, False, -1, 0.0, "0", [], {}):
            with self.subTest(round=bad):
                self.post({"rounds": {task.id: 0, "other": bad}}, 400)
                self.assertFalse(task.archived)

    def test_invalid_single_action_cannot_invert_intent(self):
        task = self.finish()
        for body in (None, False, [], {"archive": False},
                     *({"archived": x} for x in ("false", "true", None, 1, 0, [], {}))):
            with self.subTest(body=body):
                self.post(body, 400, task.id)
                self.assertFalse(task.archived)

    def test_bad_request_body_is_not_a_legacy_empty_object(self):
        task = self.finish()
        for task_id in (None, task.id):
            for body, length in [(b"", 0), (b"{}", -1), (b"{}", "invalid"), (b"{}", 3),
                                 (b"\xff", 1), (b"[" * 1500 + b"]" * 1500, 3000)]:
                with self.subTest(task=task_id, length=length):
                    self.post(body, 400, task_id, length=length)
                    self.assertFalse(task.archived)
        self.post(b"", 400, task.id, suffix="/")
        self.assertFalse(task.archived)

    def test_single_archive_is_explicit_and_reversible(self):
        self.post({"archived": True}, 404, "task-missing")
        task = self.create()
        self.post({"archived": True}, 409, task.id)
        self.engine.mark_running(task.id)
        self.post({"archived": True}, 409, task.id)
        self.engine.report(task.id, True, "需要环境")
        self.engine.await_answer(task.id, 0, "哪个环境？", "需要环境")
        self.post({"archived": True}, 409, task.id)
        self.assertFalse(task.archived)
        failed = self.finish(False)
        self.assertTrue(self.post({}, task_id=failed.id)["task"]["archived"])
        self.assertFalse(self.post({"archived": False}, task_id=failed.id)["task"]["archived"])
        self.assertEqual(failed.error, "timeout after 60s")

    def test_pending_followup_cannot_be_hidden_between_report_and_claim(self):
        task = self.engine.mark_running(self.create().id)
        self.engine.append(task.id, "再检查一个文件", "followup")
        self.engine.report(task.id, True, "第一轮完成")
        self.assertEqual(self.post({"rounds": {task.id: 0}})["count"], 0)
        self.post({"archived": True}, 409, task.id)
        self.assertFalse(task.archived)
        self.assertEqual(self.engine.claim_round(task.id), "再检查一个文件")

    def test_continuation_after_explicit_archive_preserves_both_deliveries(self):
        task = self.create()
        self.engine.report(task.id, False, "timeout after 60s", artifacts=[], actual_model="first-model")
        server.handle_worker_report({"task_id": task.id, "round": 0})
        self.post({"archived": True}, task_id=task.id)
        self.engine.append(task.id, "继续核对", "second")
        self.assertFalse(task.archived)
        self.engine.claim_round(task.id)
        self.engine.report(task.id, True, "已核对", artifacts=[], actual_model="next-model",
                           round_request="继续核对")
        # Process exited after persisting the result but before its delivery.
        server._engine = Engine(store=self.store)
        for _ in range(2):
            server._recover_deliveries()
            server.handle_worker_report({"task_id": task.id, "round": 0})
            server.handle_worker_report({"task_id": task.id, "round": 1})
        first, second = [json.loads(e["text"]) for e in server._events if e["kind"] == "delivery"]
        for item, number, request, model, ok in [(first, 0, "first", "first-model", False),
                                               (second, 1, "second", "next-model", True)]:
            self.assertEqual((item["task_id"], item["round"], item["request_id"], item["ok"]),
                             (task.id, number, request, ok))
            self.assertEqual(item["execution"]["actual_model"], model)
            self.assertEqual(item["execution"]["runtime"], "dsh")
        self.assertIn("60 秒", first["text"])
        self.assertIn("已核对", second["text"])
        restored = server._engine.get(task.id)
        for n, original in enumerate(["timeout after 60s", "已核对"]):
            self.assertEqual(restored.round_reports[n]["output"], original)
            handler = Mock(path=f"/api/task-output?id={task.id}&round={n}")
            handler._prompt_token_ok.return_value = True
            server.Handler.do_GET(handler)
            self.assertEqual(handler._json.call_args.args[0]["output"], original)
        self.assertFalse(restored.archived)


if __name__ == "__main__":
    unittest.main()
