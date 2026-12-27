"""执行器选择、失败以及原生会话绑定，全部使用临时目录与替身。"""
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import adapters
import engine
import server
from state_store import StateStore
from tier_router import RUNTIME_LABELS, normalize_runtime


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = StateStore(self.root / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.engine = engine.Engine(store=self.store)
        self.adapter = adapters.PiAdapter()
        running = threading.Event()
        running.set()
        self.enterContext(patch.multiple(
            server, _state_store=self.store, _engine=self.engine, _adapter=self.adapter,
            _runtime_name="pi", _runtime_cooldown={}, _input_q=queue.Queue(),
            _router_loop_running=running, _shutting_down=threading.Event(),
            _live_output={}, _active_timers={}, _latest_timing={}, append_event=Mock(),
        ))

    def test_directives(self):
        probe = {"runtimes": [{"id": rt, "ready": True} for rt in ("pi", "codex", "claude")]}
        with patch.object(adapters, "probe_all_runtimes", return_value=probe):
            choose = server._select_smart_runtime
            self.assertEqual(choose("修复代码", "/repo", "pi"), "pi")
            self.assertEqual(choose("请用 pi 修复代码", "/repo", "codex"), "pi")
            self.assertEqual(choose("不要用 Codex，让 Claude Code 来写", "/repo"), "claude")
            self.assertEqual(choose("不要用 Claude 或 Codex 修复代码", "/repo", "codex"), "pi")
            self.assertEqual(choose("比较 Claude 和 Codex"), "pi")
            self.assertEqual(choose("别用 Pi、Claude 和 Codex"), "blocked")
            probe["runtimes"] = []
            self.assertEqual(choose("请使用 Codex 改代码"), "codex")

    def test_explicit_directives_override_default_but_model_hints_do_not(self):
        probe = {"runtimes": [{"id": rt, "ready": True} for rt in adapters.AGENT_RUNTIMES]}
        probe["runtimes"].extend([{"id": "gh", "ready": True}, {"id": "git-cli", "ready": True}])
        with patch.object(adapters, "probe_all_runtimes", return_value=probe):
            choose = server._select_smart_runtime
            self.assertEqual(choose("修复代码"), "pi")
            self.assertEqual(choose("架构设计"), "pi")
            self.assertEqual(choose("比较 OpenCode 和 Gemini CLI"), "pi")
            self.assertEqual(choose("别用 pi、claude、codex、dsh、gemini、opencode 和 aider"), "blocked")
            self.assertEqual(choose("不用 Claude 或 Codex 修复代码"), "pi")
            self.assertEqual(choose("不要用 DSH，让 Gemini CLI 来写", "/repo", "dsh"), "gemini")
            for rt in ("dsh", "gemini", "opencode", "aider"):
                self.assertEqual(choose("修复代码", "/repo", rt), "pi")
                self.assertEqual(choose(f"请用 {RUNTIME_LABELS[rt]} 处理", auto=False), rt)
                self.assertEqual(server._source_runtime(rt), "")
            server._mark_runtime_unhealthy("opencode")
            self.assertEqual(choose("修复代码", "/repo", "opencode"), "pi")
            self.assertEqual(choose("用 OpenCode 修复代码", "/repo"), "opencode")
            probe["runtimes"] = [{"id": "gemini", "ready": False}, {"id": "dsh", "ready": True}]
            self.assertEqual(choose("整理数据", "", "gemini"), "pi")
            self.assertEqual(choose("用 Gemini CLI 整理数据"), "gemini")
        for name in ("gh", "git-cli", "not-codex", "--claude", "unknown"):
            self.assertEqual(normalize_runtime(name), "")

    def test_missing_does_not_fallback(self):
        with patch.object(adapters, "resolve_runtime_bin", return_value=None), patch("adapters.subprocess.Popen") as popen:
            for rt in ("claude", "codex", "blocked", "dsh", "gemini", "opencode", "aider", "antigravity"):
                self.assertFalse(self.adapter.run("test", "sid", str(self.root), runtime=rt).ok)
            popen.assert_not_called()

    def make_task(self, rt):
        task = self.engine.create("test", runtime=rt, workspace=str(self.root / rt))
        return self.engine.mark_running(task.id)

    def test_no_reexecution_after_failure(self):
        def partial_write(*args, **kwargs):
            (Path(kwargs["cwd"]) / "partial.md").write_text("partial")
            raise TypeError("failed after edit")

        task = self.make_task("codex")
        with patch.object(self.adapter, "run", side_effect=partial_write) as run:
            server._run_one_round(task.id, "test", 0, None)
            run.assert_called_once()
        self.assertEqual(self.engine.get(task.id).state, engine.FAILED)
        self.assertEqual(self.engine.get(task.id).runtime, "codex")

    def test_native_resume(self):
        cli = self.root / "fake"
        cli.write_text("""#!/bin/sh
echo '{"type":"thread.started","thread_id":"codex-1"}'
echo '{"type":"system","subtype":"init","session_id":"claude-1"}'
echo '{"type":"result","result":"ok"}'
""")
        cli.chmod(0o700)
        with patch.object(adapters, "resolve_runtime_bin", return_value=str(cli)):
            for rt in ("claude", "codex"):
                task = self.make_task(rt)
                server._run_one_round(task.id, "test", 0, None)
                self.assertEqual(self.store.get_runtime_session(task.session_id, rt), rt + "-1")
                self.engine.append(task.id, "followup")
                text = self.engine.claim_round(task.id)
                with patch("adapters.subprocess.Popen", wraps=adapters.subprocess.Popen) as popen:
                    server._run_one_round(task.id, text, 1, None)
                    argv = popen.call_args.args[0]
                    self.assertNotIn("--dangerously-skip-permissions", argv)
                    self.assertIn("--resume" if rt == "claude" else "resume", argv)
                    self.assertIn(rt + "-1", argv)
                    self.assertEqual(argv[-1], "followup")

    def test_old_tasks_get_bounded_context(self):
        task = self.make_task("codex")
        self.engine.report(task.id, True, "a" * 20000, task.workspace)
        self.engine.append(task.id, "followup")
        text = self.engine.claim_round(task.id)
        with patch.object(self.adapter, "run", return_value=adapters.PiResult(True, "ok")) as run:
            server._run_one_round(task.id, text, 1, None)
            prompt = run.call_args.args[0]
            self.assertIn("任务摘要", prompt)
            self.assertLess(len(prompt), 1700)
            self.assertTrue(prompt.endswith("followup"))

    def test_extra_agent_session_continuity(self):
        for rt in ("dsh", "gemini", "opencode", "aider", "antigravity"):
            with self.subTest(runtime=rt):
                task = self.make_task(rt)
                def worker(text, session_id, **kwargs):
                    if rt != "aider" and not kwargs["native_session"]:
                        kwargs["on_session"](rt + "-session")
                    return adapters.PiResult(True, "上轮结论")

                with patch.object(self.adapter, "run", side_effect=worker) as run:
                    server._run_one_round(task.id, "test", 0, None)
                    self.engine.append(task.id, "followup")
                    server._run_one_round(task.id, self.engine.claim_round(task.id), 1, None)
                    self.assertEqual(run.call_count, 2)
                    prompt = run.call_args.args[0]
                    self.assertEqual(run.call_args.kwargs["runtime"], rt)
                    if rt == "aider":
                        self.assertNotIn("native_session", run.call_args.kwargs)
                        self.assertIn("任务摘要", prompt)
                        self.assertIn("上轮结论", prompt)
                        self.assertTrue(prompt.endswith("followup"))
                    else:
                        self.assertEqual(run.call_args.kwargs["native_session"], rt + "-session")
                        self.assertEqual(prompt, "followup")

    def test_return_after_handoff_starts_a_fresh_native_session(self):
        task = self.make_task("dsh")
        self.engine.report(task.id, True, "initial", task.workspace)
        original = task.session_id
        self.store.bind_runtime_session(original, "dsh", "old-session")
        with patch.object(server, "_effects", Mock()), patch.object(
            self.adapter, "run", return_value=adapters.PiResult(True, "done")
        ) as run:
            for rt in ("gemini", "dsh"):
                server.handle_switch_runtime(task.id, rt)
                prompt = self.engine.claim_round(task.id)
                server._run_one_round(task.id, prompt, task.round, None)
                self.assertEqual(run.call_args.kwargs["native_session"], "")
                self.assertIn("任务交接单", run.call_args.args[0])
                run.call_args.kwargs["on_session"](rt + "-new")
                self.assertEqual(self.store.get_runtime_session(task.session_id, rt), rt + "-new")
        self.assertEqual(self.store.get_runtime_session(original, "dsh"), "old-session")
