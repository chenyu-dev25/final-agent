import stat
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from engine import COMPLETED, INTERRUPTED, RUNNING, STOPPED, STOPPING, Engine
from state_store import StateStore, workspace_sequence


class StateStoreTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "private" / "state.sqlite3"

    def test_external_and_branch_session_identity_after_restart(self):
        binding = {"native_id": "native-1", "runtime": "codex", "workspace": "/workspace",
                   "file": "/sessions/native-1.jsonl"}
        with closing(StateStore(self.path)) as store:
            engine = Engine(store=store)
            task = engine.create("接续", runtime="codex", workspace="/workspace", external=binding)
            engine.report(task.id, True, "done", artifacts=[])
            branch = engine.create("分支", parent_id=task.id)
            engine.report(branch.id, True, "done", artifacts=[])
            engine.set_archived(branch.id)
            with self.assertRaises(ValueError):
                store.bind_runtime_session(task.session_id, "codex", "another")
            with self.assertRaises(ValueError):
                store.bind_runtime_session(branch.session_id, "codex", "native-1")
            with self.assertRaises(ValueError):
                store.save_task({**vars(task), "session_id": "wrong", "text": "must roll back"})
        with closing(StateStore(self.path)) as store:
            engine = Engine(store=store)
            self.assertEqual(engine.get(task.id).text, "接续")
            self.assertEqual(store.get_runtime_session(task.session_id, "codex"), "native-1")
            self.assertEqual(engine.get(task.id).external, binding)
            self.assertEqual(engine.session_index(query="native-1")[0]["ticket_id"], task.id)
            self.assertEqual(len(engine.session_index(ticket_id=task.id)), 2)
            self.assertEqual(engine.get(branch.id).parent_id, task.id)
            self.assertTrue(engine.get(branch.id).archived)

    def test_restart_preserves_rounds_events_and_session(self):
        with closing(StateStore(self.path)) as store:
            engine = Engine(store=store)
            task = engine.create("写一份报告", "first")
            session = task.session_id
            engine.mark_running(task.id)
            engine.report(task.id, True, "初稿", "/some/preview/task-0001")
            engine.set_round_artifacts(task.id, 0, [{"name": "报告.txt"}])
            engine.append(task.id, "完善报告", "second")
            self.assertEqual(engine.claim_round(task.id), "完善报告")
            engine.report(task.id, True, "第二稿")
            engine.set_round_artifacts(task.id, 1, [{"name": "报告2.txt"}])
            store.save_event({"seq": 1, "kind": "user", "text": "写一份报告"})
            store.save_event({"seq": 2, "kind": "delivery", "text": "第二稿", "task_id": task.id})

        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        with closing(StateStore(self.path)) as restarted_store:
            engine = Engine(store=restarted_store)
            task = engine.get("task-0001")
            self.assertEqual(task.state, COMPLETED)
            self.assertEqual(task.session_id, session)
            self.assertEqual(task.workspace, "/some/preview/task-0001")
            self.assertEqual(task.round, 1)
            self.assertEqual(task.round_request_ids, {0: ["first"], 1: ["second"]})
            self.assertEqual(task.round_artifacts[0], [{"name": "报告.txt"}])
            self.assertEqual(task.artifacts(), [{"name": "报告2.txt"}])
            self.assertEqual(restarted_store.load_events(), [
                {"seq": 1, "kind": "user", "text": "写一份报告"},
                {"seq": 2, "kind": "delivery", "text": "第二稿", "task_id": task.id},
            ])
            self.assertEqual(engine.create("另一个任务").id, "task-0002")

    def test_restart_requires_explicit_resume_and_drops_old_queue(self):
        with closing(StateStore(self.path)) as store:
            engine = Engine(store=store)
            queued = engine.create("排队任务")
            active = engine.create("执行中任务")
            session = active.session_id
            engine.mark_running(active.id)
            engine.append(active.id, "已经排队的上一条")
            stopping = engine.create("停止中的任务")
            engine.begin_stop(stopping.id)

        with closing(StateStore(self.path)) as store:
            engine = Engine(store=store)
            for id in (queued.id, active.id, stopping.id):
                self.assertEqual(engine.get(id).state, INTERRUPTED)
                self.assertIsNone(engine.claim_round(id))
                self.assertFalse(engine.has_appends(id))
                self.assertEqual(engine.mark_running(id).state, INTERRUPTED)
            engine.report(active.id, True, "迟到的结果")
            self.assertEqual(engine.get(active.id).result, "")
            engine.append(active.id, "明确继续", "resume")
            self.assertEqual(engine.claim_round(active.id), "明确继续")
            self.assertEqual(engine.get(active.id).state, RUNNING)
            self.assertEqual(engine.get(active.id).session_id, session)
            self.assertEqual(engine.get(active.id).round_request_ids[1], ["resume"])

    def test_stop_takes_precedence_over_late_worker_results(self):
        with closing(StateStore(self.path)) as store:
            engine = Engine(store=store)
            task = engine.create("任务")
            engine.mark_running(task.id)
            engine.append(task.id, "已排队")
            self.assertEqual(engine.begin_stop(task.id).state, STOPPING)
            self.assertIsNone(engine.claim_round(task.id))
            self.assertIsNone(engine.append(task.id, "不该继续"))
            self.assertEqual(engine.mark_running(task.id).state, STOPPING)
            engine.report(task.id, True, "非常晚的结果")
            engine.set_round_artifacts(task.id, 0, [{"name": "late.txt"}])
            self.assertEqual(task.result, "")
            self.assertEqual(task.round_artifacts, {})
            self.assertEqual(engine.finish_stop(task.id).state, STOPPED)
        with closing(StateStore(self.path)) as store:
            self.assertEqual(Engine(store=store).get(task.id).state, STOPPED)

    def test_first_seq_reserves_lower_bound_and_validates(self):
        with self.assertRaises(ValueError):
            Engine(first_seq=-1)
        self.assertEqual(Engine(first_seq=3).create("a").id, "task-0004")

    def test_first_seq_does_not_clobber_persisted_ids(self):
        with closing(StateStore(self.path)) as store:
            for i in range(5):
                Engine(store=store).create(f"t{i}")  # task-0001..task-0005
            # 持久化的 ID 优先：更低的 first_seq 不会让序列回退到占用过的编号
            engine = Engine(store=store, first_seq=3)
            self.assertEqual(engine.create("b").id, "task-0006")

    def test_workspace_sequence_reserves_pre_db_task_paths(self):
        out_dir = Path(self.path).parent / "out"
        out_dir.mkdir(parents=True)
        (out_dir / "task-0001").mkdir()
        (out_dir / "task-0002").mkdir()
        (out_dir / "task-0003").symlink_to(out_dir / "task-0002")  # 符号链接也算占用
        (out_dir / "task-0100").mkdir()
        (out_dir / "other-0005").mkdir()  # 非本前缀，不算
        self.assertEqual(workspace_sequence(out_dir), 100)
        # 全新 DB + 旧目录：首个新任务不撞旧路径
        engine = Engine(first_seq=workspace_sequence(out_dir))
        self.assertEqual(engine.create("c").id, "task-0101")

    def test_workspace_sequence_empty_or_missing_output_dir(self):
        out_dir = Path(self.path).parent / "empty"
        out_dir.mkdir(parents=True)
        self.assertEqual(workspace_sequence(out_dir), 0)
        self.assertEqual(workspace_sequence(out_dir / "missing"), 0)

    def test_failed_persistence_does_not_publish_the_mutation(self):
        with closing(StateStore(self.path)) as store:
            engine = Engine(store=store)
            task = engine.create("任务")
            with patch.object(store, "save_task", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    engine.append(task.id, "待写入的输入")
                with self.assertRaises(OSError):
                    engine.create("还没有写入的新任务")
            self.assertEqual(task.appends, [])
            self.assertEqual(engine.create("下一个任务").id, "task-0002")

    def test_structured_tables_fts5_search_and_filters(self):
        with closing(StateStore(self.path)) as store:
            store.save_task({
                "id": "task-0001",
                "text": "整理本周搜索推荐转化率波动原因并输出周报",
                "state": "completed",
                "source_type": "local_inbox",
                "tier": "standard",
                "model": "DeepSeek-V4.1-Flash",
                "round": 0,
                "result": "已完成本周转化率归因分析",
                "round_artifacts": {0: [{"name": "运营周报.md", "path": "运营周报.md", "size": 1840}]},
            })
            store.save_task({
                "id": "task-0002",
                "text": "修复 PR #1619 slice 边界单测失败",
                "state": "failed",
                "source_type": "github",
                "tier": "pro",
                "model": "Kimi-K2.7-Code",
                "round": 1,
                "error": "assert slice out of bounds",
            })

            # 2-char Chinese substring (LIKE fallback)
            res_2c = store.search_tasks("周报")
            self.assertEqual([t["id"] for t in res_2c], ["task-0001"])

            # >=3-char Chinese FTS5 trigram match
            res_fts = store.search_tasks("转化率波动")
            self.assertEqual([t["id"] for t in res_fts], ["task-0001"])

            # Search by artifact filename
            res_art = store.search_tasks("运营周报.md")
            self.assertEqual([t["id"] for t in res_art], ["task-0001"])

            # Inline structured filters + free text
            res_filter = store.search_tasks("state:failed slice")
            self.assertEqual([t["id"] for t in res_filter], ["task-0002"])
            res_source = store.search_tasks("source:local_inbox tier:standard")
            self.assertEqual([t["id"] for t in res_source], ["task-0001"])

            # Runs and artifacts persisted cleanly
            self.assertEqual(len(store.load_task_runs("task-0001")), 1)
            self.assertEqual(store.load_task_artifacts("task-0001")[0]["name"], "运营周报.md")

    def test_triggers_and_persistent_effects_survive_restart(self):
        from effects import Effects

        # 1. Enqueue triggers & effects before restart (without starting worker)
        with closing(StateStore(self.path)) as store:
            store.save_trigger({
                "id": "trig-1",
                "source_type": "local_inbox",
                "source_name": "本地收件箱 · 新品运营群",
                "content": "@你 核对本周转化率波动",
            })
            self.assertEqual(len(store.list_triggers("pending")), 1)
            store.update_trigger_status("trig-1", "accepted", task_id="task-0001")
            self.assertEqual(store.list_triggers("accepted")[0]["task_id"], "task-0001")

            # Coalescing same (kind, key)
            store.enqueue_effect("relay", "k1", {"text": "old"})
            store.enqueue_effect("relay", "k1", {"text": "latest"})
            self.assertEqual(store.pending_effect_count(), 1)

        # 2. Restart: persistent Effects consumes the survived row
        seen = []
        with closing(StateStore(self.path)) as store:
            eff = Effects(worker_per_kind=1, store=store, base_backoff_sec=0.05)
            eff.handle("relay", lambda p: seen.append(p["text"]))
            eff.start()
            eff.drain(timeout=3.0)
            eff.close()
            self.assertEqual(seen, ["latest"])
            self.assertEqual(store.pending_effect_count(), 0)

