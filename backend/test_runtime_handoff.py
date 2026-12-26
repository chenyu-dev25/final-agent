"""Tests for multi-runtime agent handoff, structured Handoff Brief, and runtime switching."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import adapters
import engine as engine_mod
import router_llm as router_llm_mod
import server
from effects import Effects, make_launch_effect
from state_store import StateStore
from tier_router import build_handoff_brief, normalize_runtime


class RuntimeHandoffTests(unittest.TestCase):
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
        self.addCleanup(self._cleanup)

        server._state_store = self.store
        server._engine = engine_mod.Engine(store=self.store)
        server._events.clear()
        server._event_seq = 0
        server._task_busy.clear()
        server._shutting_down.clear()
        server._router_loop_running.clear()
        server._runtime_name = "pi"

    def _cleanup(self):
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

    @patch.object(adapters, "_find_binary", lambda name: "/stub/" + name)
    @patch.object(adapters, "_check_runtime_auth", lambda _: (True, "stub"))
    def test_detect_runtimes_and_cli_commands(self):
        rts = adapters.detect_runtimes()
        self.assertEqual([r["id"] for r in rts],
                         ["pi", "claude", "codex", "dsh", "gemini", "opencode", "aider", "antigravity"])
        self.assertEqual((rts[-1]["name"], rts[-1]["bin"]), ("Antigravity", "agy"))
        for item in rts:
            self.assertTrue(item["available"])
            self.assertEqual(normalize_runtime(item["name"]), item["id"])
        self.assertEqual(normalize_runtime("Claude Code"), "claude")
        self.assertEqual(normalize_runtime("codex"), "codex")
        self.assertEqual(normalize_runtime("pi"), "pi")

        pa = adapters.PiAdapter(cli="pi")
        cmd_c = pa._command("hello", "sid", "/tmp", runtime="claude")
        self.assertIn("-p", cmd_c)
        self.assertIn("hello", cmd_c)
        cmd_x = pa._command("hello", "sid", "/tmp", runtime="codex")
        self.assertIn("exec", cmd_x)
        self.assertIn("--skip-git-repo-check", cmd_x)

    def test_handoff_brief_and_pi_to_codex_switch_preserves_workspace_and_runs(self):
        worker_py = self.tmp / "multi_worker.py"
        worker_py.write_text(
            "import os, sys, pathlib\n"
            "rt = os.environ.get('FA_TASK_RUNTIME', 'pi')\n"
            "prompt = sys.argv[-1]\n"
            "if rt == 'pi':\n"
            "    pathlib.Path('draft.txt').write_text('pi draft v1', encoding='utf-8')\n"
            "    print('PI_DONE draft.txt created', flush=True)\n"
            "else:\n"
            "    has_draft = pathlib.Path('draft.txt').exists()\n"
            "    has_brief = '任务交接单' in prompt and 'draft.txt' in prompt\n"
            "    pathlib.Path('final.txt').write_text(f'{rt}:draft={has_draft}:brief={has_brief}', encoding='utf-8')\n"
            "    print(f'HANDOFF_OK runtime={rt} draft={has_draft} brief={has_brief}', flush=True)\n",
            encoding="utf-8",
        )
        server._adapter = adapters.PiAdapter(cli=str(worker_py), timeout=15.0)
        eff = Effects(worker_per_kind=2, store=self.store)
        server._effects = eff
        eff.handle("launch", make_launch_effect(server._engine, server.launch_worker))
        eff.handle("relay", lambda p: server.append_event(p.get("kind") or "router", p["text"], request_id=p.get("request_id")))
        eff.start()
        server._router_llm = None

        # Round 0: Run on Pi
        t = server._engine.create("编写架构初稿", request_id="req-1", runtime="pi")
        first_sid = t.session_id
        eff.enqueue("launch", t.id, {"task_id": t.id})
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and server._engine.get(t.id).state != engine_mod.COMPLETED:
            time.sleep(0.05)
        self.assertEqual(server._engine.get(t.id).state, engine_mod.COMPLETED)
        self.assertEqual([a["name"] for a in server._engine.get(t.id).artifacts()], ["draft.txt"])

        # Handoff: Pi -> Codex with structured brief
        res = server.handle_switch_runtime(t.id, "codex", note="请基于 draft.txt 补齐最终稿", request_id="req-2")
        self.assertIsNotNone(res)
        self.assertEqual(res["from_runtime"], "pi")
        self.assertEqual(res["runtime"], "codex")
        self.assertIn("任务交接单", res["handoff_brief"])
        self.assertIn("draft.txt", res["handoff_brief"])

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = server._engine.get(t.id)
            if cur.state == engine_mod.COMPLETED and cur.round >= 1:
                break
            time.sleep(0.05)

        final_t = server._engine.get(t.id)
        self.assertEqual(final_t.state, engine_mod.COMPLETED)
        self.assertEqual(final_t.runtime, "codex")
        self.assertNotEqual(final_t.session_id, first_sid)
        self.assertEqual(len(final_t.runtime_history), 1)
        self.assertIn("HANDOFF_OK runtime=codex draft=True brief=True", final_t.result)

        # Verify SQLite task_runs recorded BOTH runtimes across rounds
        runs = self.store.load_task_runs(t.id)
        self.assertEqual([(r["round"], r["runtime"]) for r in runs], [(0, "pi"), (1, "codex")])

    def test_conversational_switch_runtime_tool_call(self):
        worker_py = self.tmp / "echo_rt.py"
        worker_py.write_text("import os\nprint('RT=' + os.environ.get('FA_TASK_RUNTIME', ''), flush=True)\n", encoding="utf-8")
        server._adapter = adapters.PiAdapter(cli=str(worker_py), timeout=15.0)
        eff = Effects(worker_per_kind=1, store=self.store)
        server._effects = eff
        eff.handle("launch", make_launch_effect(server._engine, server.launch_worker))
        eff.handle("relay", lambda p: server.append_event(p.get("kind") or "router", p["text"], request_id=p.get("request_id")))
        eff.start()

        t = server._engine.create("优化 SQL 查询", runtime="pi")
        server._engine.report(t.id, True, "已定位慢查询", str(self.tmp / "out" / t.id))

        def fake_switch_chat(messages, tools):
            if messages[-1]["role"] == "tool" or "worker_report" in messages[-1]["content"]:
                return {"content": "", "tool_calls": []}
            return {
                "content": "",
                "tool_calls": [{
                    "id": "sw1",
                    "function": {
                        "name": "orchestrator_route",
                        "arguments": '{"decisions":[{"kind":"switch_runtime","trigger_id":"r-sw","ticket_id":"task-0001","target_runtime":"claude","note":"让 Claude Code 重写索引方案"}]}',
                    },
                }],
            }

        server._router_llm = router_llm_mod.RouterLLM(tool_chat_fn=fake_switch_chat)
        server.handle_line("把 task-0001 换成 Claude Code 接着做", request_id="r-sw")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = server._engine.get(t.id)
            if cur.state == engine_mod.COMPLETED and cur.round >= 1:
                break
            time.sleep(0.05)
        cur = server._engine.get(t.id)
        self.assertEqual(cur.runtime, "claude")
        self.assertIn("RT=claude", cur.result)


if __name__ == "__main__":
    unittest.main()
