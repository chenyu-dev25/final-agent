"""PiAdapter.stop 的确定性回归测试（早停 / 进程组清理 / 跨任务隔离）。

不联网、无 provider、无凭据：全部用本地假 runtime 脚本（.py → 当前解释器跑）。
跑法：
    cd backend && python3 -m unittest test_pi_stop -v
    （或  python3 -m unittest discover -s backend）
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import adapters  # noqa: E402


def _write(path: str, content: str) -> str:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return path


# 假 pi 长时间存活：写 sentinel 后睡 15s（让 stop 能在进程仍登记期间被调用）。
_RUNNING_SRC = '''
import json, os, sys, time
cwd = os.getcwd()
with open(os.path.join(cwd, "sentinel.txt"), "w", encoding="utf-8") as fh:
    fh.write("ran")
sys.stdout.write(json.dumps({"type": "message_end",
    "message": {"role": "assistant",
                "content": [{"type": "text", "text": "hi"}]}}) + "\\n")
sys.stdout.flush()
time.sleep(15)
'''


def _alive(pid: int) -> bool:
    """pid 是否还活着（kill(pid, 0)）。POSIX。"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# 一旦真正 launch 就在 cwd 写 sentinel.txt（证明「执行被执行过」）。
_SENTINEL_SRC = '''
import json, os, sys
cwd = os.getcwd()
with open(os.path.join(cwd, "sentinel.txt"), "w", encoding="utf-8") as fh:
    fh.write("ran")
sys.stdout.write(json.dumps({"type": "message_end",
    "message": {"role": "assistant",
                "content": [{"type": "text", "text": "did-run"}]}}) + "\\n")
sys.stdout.flush()
'''

# 假 pi：父进程拉起一个孙进程（继承父进程组 + 继承 stdout 管道），孙进程忽略 SIGTERM、
# 写 grandchild.txt（自己的 pid）后睡 30s；父进程自己立即退出。于是 run 的读取循环因
# 孙进程仍占用 stdout 管道而阻塞——正好复现「父进程已退出、工具子进程残留」。
_CHILD_SRC = '''
import json, os, signal, subprocess, sys, time
cwd = os.getcwd()
grandchild = (
    "import os, signal, time;\\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN);\\n"
    "open(" + repr(os.path.join(cwd, "grandchild.txt")) + ", 'w').write(str(os.getpid()));\\n"
    "time.sleep(30)\\n"
)
subprocess.Popen([sys.executable, "-c", grandchild])   # 继承本进程组，不另起 new session
sys.stdout.write(json.dumps({"type": "message_end",
    "message": {"role": "assistant",
                "content": [{"type": "text", "text": "hi"}]}}) + "\\n")
sys.stdout.flush()
sys.exit(0)
'''


class EarlyStopTests(unittest.TestCase):
    def _adapter(self, tmp: str, fake_name: str = "fake_sentinel.py", **kw):
        fake = _write(os.path.join(tmp, fake_name), _SENTINEL_SRC)
        return adapters.PiAdapter(cli=fake, timeout=10.0, **kw)

    def test_stop_before_run_never_launches(self):
        """stop 早于 Popen 注册：run 绝不 launch → 永不创建 sentinel（确定性）。"""
        with tempfile.TemporaryDirectory() as tmp:
            adapter = self._adapter(tmp)
            cwd = os.path.join(tmp, "cwd")
            os.makedirs(cwd)

            ret = adapter.stop("task-0001")   # 早停：此时 _running 里还没有进程
            self.assertFalse(ret, "早停没有活动进程可终止 → 返回 False")

            r = adapter.run("go", session_id="s", cwd=cwd, task_id="task-0001")
            self.assertFalse(r.ok)
            self.assertEqual(r.output, "stopped")
            # 关键回归：取消后执行真的从未发生过
            self.assertFalse(os.path.exists(os.path.join(cwd, "sentinel.txt")))

    def test_cancel_is_per_task_never_leaks_across_tasks(self):
        """取消按 task_id 隔离：被停任务不 launch，别的任务照常运行。"""
        with tempfile.TemporaryDirectory() as tmp:
            adapter = self._adapter(tmp, "fake_a.py")
            cwd_a = os.path.join(tmp, "a")
            cwd_b = os.path.join(tmp, "b")
            os.makedirs(cwd_a)
            os.makedirs(cwd_b)

            adapter.stop("task-B")            # 只取消 B，不碰 A
            r_a = adapter.run("one", session_id="s", cwd=cwd_a, task_id="task-A")
            r_b = adapter.run("two", session_id="s", cwd=cwd_b, task_id="task-B")

            self.assertTrue(r_a.ok, r_a.output)                        # A 不受影响
            self.assertTrue(os.path.exists(os.path.join(cwd_a, "sentinel.txt")))
            self.assertFalse(r_b.ok)                                   # B 已取消
            self.assertFalse(os.path.exists(os.path.join(cwd_b, "sentinel.txt")))

    def test_stop_during_spawn_registration_race_kills(self):
        """并发 stop 等待登记结束，确认停掉本次启动的进程。"""
        with tempfile.TemporaryDirectory() as tmp:
            fake = _write(os.path.join(tmp, "fake_race.py"), _RUNNING_SRC)
            adapter = adapters.PiAdapter(cli=fake, timeout=30.0, stop_grace=.2)
            cwd = os.path.join(tmp, "cwd")
            os.makedirs(cwd)

            real_popen = subprocess.Popen
            entered = threading.Event()
            release = threading.Event()
            stopping = threading.Event()
            outcomes = {}

            def patched(*args, **kwargs):
                proc = real_popen(*args, **kwargs)
                entered.set()
                release.wait(4)
                return proc

            def stop():
                stopping.set()
                outcomes["stopped"] = adapter.stop("task-0001")

            work = threading.Thread(target=lambda: outcomes.update(
                result=adapter.run("go", session_id="s", cwd=cwd, task_id="task-0001")))
            stopper = threading.Thread(target=stop)
            with patch.object(subprocess, "Popen", side_effect=patched):
                work.start()
                try:
                    self.assertTrue(entered.wait(3))
                    stopper.start()
                    self.assertTrue(stopping.wait(3))
                finally:
                    release.set()
                stopper.join(3)
                work.join(3)
            self.assertTrue(outcomes["stopped"])
            self.assertFalse(outcomes["result"].ok)

    def test_stop_running_process_returns_true(self):
        """stop 运行中的进程 → 返回 True（终止了活动进程），进程被杀。"""
        with tempfile.TemporaryDirectory() as tmp:
            fake = _write(os.path.join(tmp, "fake_run.py"), _RUNNING_SRC)
            adapter = adapters.PiAdapter(cli=fake, timeout=30.0)
            cwd = os.path.join(tmp, "cwd")
            os.makedirs(cwd)

            result = {}

            def _run():
                result["r"] = adapter.run("go", session_id="s", cwd=cwd, task_id="task-0001")

            t = threading.Thread(target=_run)
            t.start()
            # 等 sentinel 由运行中的假 pi 写出来（确保进程已存活并登记）
            deadline = time.time() + 10
            while time.time() < deadline and not os.path.exists(os.path.join(cwd, "sentinel.txt")):
                time.sleep(0.01)
            self.assertTrue(os.path.exists(os.path.join(cwd, "sentinel.txt")))
            with adapter._running_lock:
                proc = adapter._running.get("task-0001")
            self.assertIsNotNone(proc, "run 应已把进程登记进 _running")

            ret = adapter.stop("task-0001")
            self.assertTrue(ret, "终止了活动进程 → 返回 True")
            t.join(timeout=10)
            self.assertFalse(t.is_alive(), "stop 后 run 应返回")
            self.assertIsNotNone(result.get("r"), "run 应已返回结果")
            # 进程是开跑后在读循环里被 TERM 杀的：按 dsh 语义如实报失败（信号退出），不是早期 not-launched。
            self.assertFalse(result["r"].ok)


@unittest.skipUnless(hasattr(os, "killpg"), "POSIX process groups required")
class ProcessGroupCleanupTests(unittest.TestCase):
    """进程组 TERM→KILL：父进程已退出、工具子进程残留时照样收干净。"""

    def test_waits_for_group_after_kill_even_when_parent_is_gone(self):
        proc = Mock()
        proc.poll.return_value = 0
        signals, checks, sleeps = [], [], []

        def alive(_):
            if signals[-1] == signal.SIGTERM:
                return True
            checks.append(sum(sleeps))
            return len(checks) == 1

        with patch.object(adapters, "_signal_process_group", side_effect=lambda _, sig: signals.append(sig)), \
             patch.object(adapters, "_process_group_alive", side_effect=alive), patch.object(adapters, "time") as clock:
            clock.monotonic.side_effect = lambda: sum(sleeps)
            clock.sleep.side_effect = sleeps.append
            adapters._terminate_bounded(proc, grace=0.5, poll=0.125)
        self.assertEqual(signals, [signal.SIGTERM, signal.SIGKILL])
        # The first empty group check at 0.625 precedes orphan PID cleanup.
        self.assertEqual(checks, [0.5, 0.625, 0.75])

    def test_kills_tool_child_when_parent_already_exited(self):
        """父进程已退出而工具子进程残留（占用 stdout 管道）→ stop 整组 KILL 后 run 返回、子进程死。"""
        with tempfile.TemporaryDirectory() as tmp:
            fake = _write(os.path.join(tmp, "fake_child.py"), _CHILD_SRC)
            cwd = os.path.join(tmp, "cwd")
            os.makedirs(cwd)
            # grace 调小：子进程忽略 SIGTERM，stop 会等 grace 后整组 KILL
            adapter = adapters.PiAdapter(cli=fake, timeout=20.0, stop_grace=0.5)

            result = {}

            def _run():
                result["r"] = adapter.run("go", session_id="s", cwd=cwd, task_id="task-0001")

            t = threading.Thread(target=_run)
            t.start()

            # 等孙进程写出生效 pid
            childpid_path = os.path.join(cwd, "grandchild.txt")
            child_pid = None
            deadline = time.time() + 10
            while time.time() < deadline:
                if os.path.exists(childpid_path):
                    with open(childpid_path) as fh:
                        child_pid = int(fh.read().strip())
                    break
                time.sleep(0.02)
            self.assertIsNotNone(child_pid, "工具子进程从未启动")
            self.assertTrue(_alive(child_pid), "stop 前子进程应存活")

            # run 此刻被残留子进程占住的 stdout 管道阻塞（父进程已退出），读循环不会自行返回
            self.assertTrue(t.is_alive(), "父进程已退出但子进程残留 → run 应仍阻塞")

            ret = adapter.stop("task-0001")
            self.assertTrue(ret, "终止了活动进程 → 返回 True")

            t.join(timeout=10)
            self.assertFalse(t.is_alive(), "stop 整组 KILL 后 run 应返回")
            self.assertFalse(_alive(child_pid), "工具子进程应已被进程组 KILL 收掉")
            self.assertTrue(result.get("r").ok, result.get("r").output)
            self.assertEqual(result["r"].output, "hi")


if __name__ == "__main__":
    unittest.main()
