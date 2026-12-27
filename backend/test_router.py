"""后端（backend/）的确定性测试（替身 runtime，不联网）。"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent
MAIN = [sys.executable, str(ROOT / "main.py"), "--cli", str(ROOT / "fake_pi.py")]

# 替身 runtime 的产物别写进 ~/Documents/Final Agent 结果：测试产物混在真结果里，人分不清
os.environ["FA_OUT_DIR"] = tempfile.mkdtemp(prefix="fa-test-out-")


def run_tui(inputs: list[str], settle: float = 4.0) -> str:
    """喂一段输入，等待事件落地，返回全部输出。"""
    stdin = "\n".join(inputs) + "\n/quit\n"
    proc = subprocess.run(MAIN, input=stdin, capture_output=True, text=True, timeout=90)
    return proc.stdout


class RouterTUITests(unittest.TestCase):
    def test_ack_and_async_result(self):
        out = run_tui(["算一下 17*19"], settle=2)
        self.assertIn("收到，准备处理", out)  # LLM 未配置时的降级回执
        self.assertIn("task-0001 完成：stand-in", out)

    def test_parallel_tasks_not_blocking(self):
        out = run_tui(["任务A SLOW", "任务B SLOW"], settle=5)
        self.assertIn("收到，准备处理：任务A", out)
        self.assertIn("收到，准备处理：任务B", out)
        self.assertIn("task-0001 完成", out)
        self.assertIn("task-0002 完成", out)
        # 关键：task-0002 的 ack 必须在 task-0001 的完成推送之前（输入未被阻塞）
        self.assertLess(out.index("收到，准备处理：任务B"), out.index("task-0001 完成"))

    def test_append_rounds_same_session(self):
        out = run_tui(["第一轮 SLOW", "/append task-0001 第二轮 SLOW"], settle=8)
        self.assertIn("接着改「task-0001」：第二轮 SLOW", out)
        self.assertIn("续接第 2 轮", out)
        # 同一 session-id 续接（替身回显 session）；session 身份每任务唯一 uuid，不再是确定性 fa-task-0001
        sessions = re.findall(r"stand-in\[session=([^\]]+)\] reply to:", out)
        self.assertGreaterEqual(len(sessions), 2, out)
        self.assertNotEqual(sessions[0], "fa-task-0001")
        self.assertEqual(len(set(sessions)), 1, out)      # 两轮同一会话
        self.assertIn("reply to: 第二轮", out)

    def test_failure_reported_not_silent(self):
        out = run_tui(["这次 FAIL"], settle=2)
        self.assertIn("task-0001 失败", out)
        self.assertNotIn("task-0001 完成", out)

    def test_append_to_completed_resumes(self):
        out = run_tui(["先算 1+1", "/append task-0001 再算 2+2"], settle=4)
        self.assertIn("task-0001 完成", out)
        # 已完成任务的追加：恢复运行并续接同一会话
        self.assertIn("续接", out)
        self.assertIn("reply to: 再算 2+2", out)

    def test_status_cards(self):
        out = run_tui(["任务A SLOW", "/status"], settle=4)
        self.assertTrue("task-0001[queued]" in out or "task-0001[running]" in out, out)
        self.assertIn("「任务A SLOW」", out)

    def test_unknown_append(self):
        out = run_tui(["/append task-9999 无效"], settle=1)
        self.assertIn("没有这个任务", out)

    def test_stop_running_task(self):
        out = run_tui(["慢慢算 SLOW", "/stop task-0001", "/append task-0001 再补一句"], settle=6)
        self.assertIn("已按你的要求停止", out)
        # dsh 纪律：人 stop 的任务不能被 append 恢复
        self.assertIn("不能再被追加", out)
        # 终态通知不再重复（stop 回执之外没有第二条终态推送）
        self.assertEqual(out.count("已按你的要求停止"), 1)

    def test_stop_prevents_terminal_notification_after_kill(self):
        # 停止后 worker 被杀，不应再有 "✗ 失败" 推送（避免与 stop 回执重复）
        out = run_tui(["慢慢算 SLOW", "/stop task-0001"], settle=6)
        self.assertIn("已按你的要求停止", out)
        self.assertNotIn("task-0001 失败", out)


class WorkspaceTests(unittest.TestCase):
    def test_demo_file_exists_on_disk_and_matches_the_table(self):
        """首屏样例表下面的「打开」「在 Finder 中显示」要有真东西可开。"""
        import os
        import tempfile
        sys.path.insert(0, str(ROOT))
        import adapters

        with tempfile.TemporaryDirectory() as tmp:
            os.environ["FA_OUT_DIR"] = tmp
            try:
                path = adapters.demo_file()
                self.assertTrue(os.path.isfile(path))
                self.assertEqual(os.path.basename(path), "运营数据.csv")
                with open(path, encoding="utf-8") as fh:
                    lines = [ln for ln in fh.read().splitlines() if ln]
                self.assertEqual(lines[0], "渠道,新增用户,转化率,收入")
                self.assertEqual(len(lines), 6)                      # 表头 + 五个渠道
                self.assertEqual(lines[1].split(",")[0], "搜索推荐")
                self.assertEqual(adapters.demo_file(), path)         # 第二次不再重写
            finally:
                os.environ.pop("FA_OUT_DIR", None)

    def test_workspace_is_persistent_and_overridable(self):
        """产物目录不能是 mkdtemp：临时目录会被系统清，右栏给的路径就没意义了。"""
        import os
        import tempfile
        sys.path.insert(0, str(ROOT))
        import adapters

        with tempfile.TemporaryDirectory() as tmp:
            os.environ["FA_OUT_DIR"] = tmp
            try:
                path = adapters.task_workspace("task-0007")
            finally:
                os.environ.pop("FA_OUT_DIR", None)
            self.assertEqual(path, os.path.join(tmp, "task-0007"))
            self.assertTrue(os.path.isdir(path))

        # 默认落在家目录下，不是系统临时目录
        prev = os.environ.pop("FA_OUT_DIR", None)
        try:
            default = adapters.task_workspace("task-0008")
            self.assertTrue(default.startswith(os.path.expanduser("~") + os.sep), default)
            self.assertNotIn(os.sep + "T" + os.sep, default)
            os.rmdir(default)  # 这次只是为了看路径，别在家目录留空壳
        finally:
            if prev is not None:
                os.environ["FA_OUT_DIR"] = prev


    def test_artifacts_only_cover_files_written_by_this_run(self):
        """产物目录按 task-id 复用，列目录不等于「本次产物」。

        现场：一次任务右栏冒出三个文件——渠道周报.csv（上次会话写的）、
        复制自测.csv（本轮）、关闭测试.md（测试套件漏写进来的）。只认本轮
        开跑之后落盘的文件，多出来的那两个不该出现在这次交付里。
        """
        import os
        import tempfile
        import time
        sys.path.insert(0, str(ROOT))
        import adapters
        from engine import Task

        with tempfile.TemporaryDirectory() as tmp:
            os.environ["FA_OUT_DIR"] = tmp
            try:
                ws = adapters.task_workspace("task-0001")
                old = os.path.join(ws, "渠道周报.csv")
                with open(old, "w", encoding="utf-8") as fh:
                    fh.write("渠道,新增用户,转化率,收入\n")
                os.utime(old, (time.time() - 3600, time.time() - 3600))
                junk = os.path.join(ws, "关闭测试.md")
                with open(junk, "w", encoding="utf-8") as fh:
                    fh.write("close-fix-ok\n")
                os.utime(junk, (time.time() - 600, time.time() - 600))

                task = Task(id="task-0001", text="创建 复制自测.csv", workspace=ws)
                task.started_at = time.time() - 5

                fresh = os.path.join(ws, "复制自测.csv")
                with open(fresh, "w", encoding="utf-8") as fh:
                    fh.write("项目,状态,备注\n首页复制,已完成,全部功能通过\n")

                self.assertEqual([a["name"] for a in task.artifacts()], ["复制自测.csv"])
                self.assertEqual(task.artifacts()[0]["size"], os.path.getsize(fresh))
            finally:
                os.environ.pop("FA_OUT_DIR", None)

    def test_artifacts_include_every_round_of_the_same_task(self):
        """续跑不另算一次任务：第一轮写的文件，第二轮还在清单里。"""
        import os
        import tempfile
        import time
        sys.path.insert(0, str(ROOT))
        import adapters
        from engine import Engine

        with tempfile.TemporaryDirectory() as tmp:
            os.environ["FA_OUT_DIR"] = tmp
            try:
                engine = Engine()
                task = engine.create("创建 复制自测.csv")
                engine.mark_running(task.id)
                ws = adapters.task_workspace(task.id)
                first = os.path.join(ws, "复制自测.csv")
                with open(first, "w", encoding="utf-8") as fh:
                    fh.write("项目,状态,备注\n")

                engine.report(task.id, True, "已创建", ws)
                time.sleep(0.05)
                engine.append(task.id, "用一句话总结这个文件")
                engine.mark_running(task.id)          # 第二轮：started_at 不该被重置
                self.assertEqual([a["name"] for a in engine.get(task.id).artifacts()],
                                 ["复制自测.csv"])
            finally:
                os.environ.pop("FA_OUT_DIR", None)


class SessionIdentityTests(unittest.TestCase):
    def test_pi_session_id_unique_per_task_across_fresh_engines_reused_for_followups(self):
        """回归：Pi session 身份每个新任务唯一（uuid），跨新 Engine 实例不回退确定性 fa-task-0001；
        同一 Task 的所有 followups 复用同一 session_id；task.id 展示不变（task-0001）。"""
        sys.path.insert(0, str(ROOT))
        from engine import Engine

        # 两个全新 Engine 实例（模拟 server 重启），同一段输入，task.id 相同
        first = Engine().create("同一段输入")
        second = Engine().create("同一段输入")

        # task.id 展示保持不变
        self.assertEqual(first.id, "task-0001")
        self.assertEqual(second.id, "task-0001")

        # Pi session 身份：unique per newly created task across fresh Engine instances（use uuid）
        self.assertTrue(first.session_id)
        self.assertNotEqual(first.session_id, second.session_id)
        self.assertNotEqual(first.session_id, first.id)
        self.assertNotEqual(first.session_id, "fa-task-0001")
        uuid.UUID(first.session_id)   # 是合法 uuid
        uuid.UUID(second.session_id)

        # reused across all followups of the same Task
        engine = Engine()
        task = engine.create("原始任务")
        sid = task.session_id
        engine.append(task.id, "追加一")                 # 运行中追加
        self.assertEqual(engine.get(task.id).session_id, sid)
        engine.claim_round(task.id)
        self.assertEqual(engine.get(task.id).session_id, sid)
        engine.report(task.id, True, "ok")
        engine.append(task.id, "追加二")                 # 终态任务再开一轮
        self.assertEqual(engine.get(task.id).session_id, sid)
        engine.claim_round(task.id)
        self.assertEqual(engine.get(task.id).session_id, sid)


# 离线假 Pi：不联网，按 pi `--mode json`（docs/json.md）吐行分隔 JSONL。
# text_delta 分块在退出前写出并 flush；掺入 thinking_delta/toolcall 与 thinking 块；
# message_end 给权威 assistant 文本；stderr 发诊断；把收到的 argv 记到 cwd/argv.jsonl。
_FAKE_JSONL_SRC = r'''
import json, os, sys, time

args = sys.argv[1:]
session_id = ""
if "--session-id" in args:
    session_id = args[args.index("--session-id") + 1]
text = ""
if "--" in args:
    text = " ".join(args[args.index("--") + 1:])

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

with open(os.path.join(os.getcwd(), "argv.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args, ensure_ascii=False) + "\n")

emit({"type": "session", "version": 3, "id": session_id,
      "timestamp": "2024-12-03T14:00:00.000Z", "cwd": os.getcwd()})
emit({"type": "agent_start"})
emit({"type": "turn_start"})
emit({"type": "message_start", "message": {"role": "assistant", "content": []}})
sys.stderr.write("diagnostic noise on stderr\n")
sys.stderr.flush()
# 推理增量：绝不能透给 on_delta，也不能进最终文本
emit({"type": "message_update", "assistantMessageEvent":
      {"type": "thinking_start", "contentIndex": 0}})
emit({"type": "message_update", "assistantMessageEvent":
      {"type": "thinking_delta", "contentIndex": 0, "delta": "secret reasoning"}})
# 纯文本增量：退出前分块写出
for chunk in ["Hello", ", ", "world"]:
    emit({"type": "message_update", "assistantMessageEvent":
          {"type": "text_delta", "contentIndex": 1, "delta": chunk}})
    time.sleep(0.01)
# 工具调用 JSON：绝不能透出
emit({"type": "message_update", "assistantMessageEvent":
      {"type": "toolcall_delta", "contentIndex": 2, "delta": "{\"tool\":1}"}})
emit({"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash", "args": {}})
emit({"type": "tool_execution_end", "toolCallId": "c1", "toolName": "bash",
      "result": {"content": []}, "isError": False})
# 权威 message_end：含 thinking 块 + text 块；最终输出取权威文本，不重复已流出的增量
emit({"type": "message_end", "message": {"role": "assistant", "content": [
    {"type": "thinking", "thinking": "secret reasoning"},
    {"type": "text", "text": "Hello, world"}
], "stopReason": "stop"}})
emit({"type": "turn_end", "message": {"role": "assistant", "content": []}, "toolResults": []})
emit({"type": "agent_end", "messages": [], "willRetry": False})
'''


class PiJsonStreamTests(unittest.TestCase):
    def _fake_jsonl(self, tmp: str) -> str:
        fake = os.path.join(tmp, "fake_pi_json.py")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write(_FAKE_JSONL_SRC)
        return fake

    def test_jsonl_chunks_before_exit_no_duplicate_no_thinking_temp_cwd_followup(self):
        """假 JSONL：分块在退出前流出；无重复最终全文；无推理/工具 JSON；
        同 session 续接同样流式；--mode json；temp cwd；权威 message_end 定稿。"""
        sys.path.insert(0, str(ROOT))
        import adapters

        with tempfile.TemporaryDirectory() as tmp:
            fake = self._fake_jsonl(tmp)
            workdir = os.path.join(tmp, "task-cwd")
            os.makedirs(workdir)
            adapter = adapters.PiAdapter(cli=fake, timeout=10.0)

            deltas1: list[str] = []
            r1 = adapter.run("hi", session_id="sess-1", cwd=workdir,
                             task_id="task-0001", on_delta=deltas1.append)
            self.assertTrue(r1.ok, r1.output)
            self.assertEqual(r1.output, "Hello, world")          # 权威 message_end 文本
            self.assertEqual(deltas1, ["Hello", ", ", "world"])  # 仅 text_delta，原样分块
            self.assertEqual("".join(deltas1), r1.output)        # 无重复最终全文
            self.assertNotIn("secret reasoning", "".join(deltas1))      # 无推理
            self.assertNotIn("secret reasoning", r1.output)
            self.assertNotIn("tool", "".join(deltas1))                  # 无工具 JSON
            self.assertNotIn("session", "".join(deltas1))
            self.assertNotIn("diagnostic", r1.output)                   # stderr 不污染输出
            self.assertEqual(r1.cwd, os.path.abspath(workdir))

            # 同 session 续接（queued followup）：第二轮同样流式 + 权威输出
            deltas2: list[str] = []
            r2 = adapter.run("again", session_id="sess-1", cwd=workdir,
                             task_id="task-0001", on_delta=deltas2.append)
            self.assertTrue(r2.ok, r2.output)
            self.assertEqual(r2.output, "Hello, world")
            self.assertEqual(deltas2, ["Hello", ", ", "world"])

            # argv：-p --mode json；同 session-id；session-dir 在 temp cwd 下
            argv_path = os.path.join(workdir, "argv.jsonl")
            self.assertTrue(os.path.isfile(argv_path))
            with open(argv_path, encoding="utf-8") as fh:
                calls = [json.loads(ln) for ln in fh if ln.strip()]
            self.assertEqual(len(calls), 2)
            for call in calls:
                self.assertIn("-p", call)
                self.assertIn("--mode", call)
                self.assertEqual(call[call.index("--mode") + 1], "json")
                self.assertEqual(call[call.index("--session-id") + 1], "sess-1")
                self.assertEqual(call[call.index("--session-dir") + 1],
                                 os.path.join(os.path.abspath(workdir), "sessions"))
            self.assertEqual(calls[0][calls[0].index("--") + 1:], ["hi"])
            self.assertEqual(calls[1][calls[1].index("--") + 1:], ["again"])

    def test_legacy_plain_text_script_still_passes(self):
        """旧本地纯文本替身（不理解 --mode json）：原文返回 + 原始行流式。"""
        sys.path.insert(0, str(ROOT))
        import adapters

        with tempfile.TemporaryDirectory() as tmp:
            fake = os.path.join(tmp, "fake_plain.py")
            with open(fake, "w", encoding="utf-8") as fh:
                fh.write("import sys\nprint('plain stand-in reply')\n")
            adapter = adapters.PiAdapter(cli=fake, timeout=10.0)
            streamed: list[str] = []
            res = adapter.run("x", session_id="s", cwd=tmp, on_delta=streamed.append)
            self.assertTrue(res.ok, res.output)
            self.assertEqual(res.output, "plain stand-in reply")
            self.assertEqual("".join(streamed).strip(), "plain stand-in reply")

    def test_server_task_delta_all_rounds_legacy_shape_and_captured_round(self):
        """server：每一轮（含排队 followup）流式 task_delta；
        kind+text=task_id:chunk 保留；top-level task_id + round；round 用捕获的本轮值。"""
        sys.path.insert(0, str(ROOT))
        import adapters
        import server
        from engine import Engine
        from router_llm import RouterLLM

        self.enterContext(patch.multiple(server, _active_timers={}, _latest_timing={}, _hermes_memory=Mock()))
        saved = (server._engine, server._adapter, server._router_llm)
        saved_events = list(server._events)
        saved_seq = server._event_seq
        prev_out = os.environ.get("FA_OUT_DIR")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                fake = self._fake_jsonl(tmp)
                os.environ["FA_OUT_DIR"] = tmp
                server._engine = Engine()
                server._adapter = adapters.PiAdapter(cli=fake, timeout=10.0)
                server._router_llm = RouterLLM()          # 未配置 → 确定性 fallback，不联网
                server._events.clear()
                server._event_seq = 0

                task = server._engine.create("第一轮")
                task.workspace = os.path.join(tmp, task.id)
                os.makedirs(task.workspace, exist_ok=True)
                server._engine.mark_running(task.id)

                # 第一轮开跑时塞一个排队追加（queued followup）
                adapter = server._adapter
                orig_run = adapter.run
                appended = [False]

                def run_and_queue(text, session_id, cwd=None, task_id=None, on_delta=None, on_started=None):
                    if not appended[0]:
                        appended[0] = True
                        server._engine.append(task_id, "排队追加")
                    return orig_run(text, session_id, cwd=cwd, task_id=task_id, on_delta=on_delta,
                                    on_started=on_started)

                adapter.run = run_and_queue          # type: ignore[assignment]
                try:
                    server.run_task_rounds(task.id)  # 同步跑完两轮
                finally:
                    adapter.run = orig_run           # type: ignore[assignment]

                deltas = [e for e in server._events if e["kind"] == "task_delta"]
                self.assertTrue(deltas, "至少一轮流式 task_delta")
                rounds_seen = set()
                for e in deltas:
                    # legacy kind + text task_id:chunk 不变
                    self.assertTrue(e["text"].startswith(task.id + ":"), e)
                    self.assertNotEqual(e["text"], task.id + ":")
                    # 新增 top-level task_id + round
                    self.assertEqual(e["task_id"], task.id)
                    self.assertIsInstance(e["round"], int)
                    rounds_seen.add(e["round"])
                # 所有轮次都流式：第 1 轮 round=0、排队 followup round=1
                self.assertEqual(rounds_seen, {0, 1}, deltas)
                # 捕获的精确轮次：round=0 的事件全部出现在 round=1 之前（不重读 engine.round）
                seq_by_round = {}
                for e in deltas:
                    seq_by_round.setdefault(e["round"], []).append(e["seq"])
                self.assertLess(max(seq_by_round[0]), min(seq_by_round[1]))
                # 每轮都拿到完整纯文本分块（无推理/工具 JSON 混入）
                for rnd in (0, 1):
                    marks = [e for e in server._events if e["kind"] == "agent_timing" and e["round"] == rnd]
                    self.assertEqual([e["timing"]["phase"] for e in marks], ["starting", "running", "returning"])
                    self.assertLess(marks[1]["seq"], min(seq_by_round[rnd]))
                    self.assertGreater(marks[2]["seq"], max(seq_by_round[rnd]))
                    chunks = "".join(e["text"].split(":", 1)[1] for e in deltas if e["round"] == rnd)
                    self.assertEqual(chunks, "Hello, world")
                self.assertEqual(server._engine.get(task.id).round, 1)
        finally:
            server._engine, server._adapter, server._router_llm = saved
            server._events.clear()
            server._events.extend(saved_events)
            server._event_seq = saved_seq
            if prev_out is None:
                os.environ.pop("FA_OUT_DIR", None)
            else:
                os.environ["FA_OUT_DIR"] = prev_out


if __name__ == "__main__":
    unittest.main()
