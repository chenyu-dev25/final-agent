from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

import verifier


class VerifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)

    def test_successful_exit_with_blocked_local_operation(self):
        from assistant_desk import attention

        for prompt, output in (
            ("打开本机的防熄屏设置", "因此无法直接检测或修改这台 Mac 的电源设置。"),
            ("在我的电脑上关闭熄屏", "我无法在“你自己的电脑”上直接完成这个设置：当前执行环境受沙箱限制。"),
            ("配置下", "**无法由我直接对你这台机器执行任何配置**。以下命令需要你自己运行。"),
            ("帮我修改系统设置", "我没有操作你电脑的权限，也没做任何改动。"),
            ("查看这台电脑的系统版本和磁盘剩余空间", "系统版本和磁盘剩余空间这次都没取到，命令被沙箱拦下。"),
            ("看看电脑的系统版本和磁盘剩余空间", "I got the disk information, but I could not read the system version directly."),
            ("查看本机系统版本", "I wasn't able to retrieve this live — every command I tried was blocked by the sandbox."),
            ("打开电脑的节能设置", "需要批准只读命令。我在每次尝试时都被拦截了。"),
            ("调整电脑电源设置", "所有命令（包括只读命令）都被沙箱拒绝。"),
            ("配置一下", "所有命令（含只读检查）都被 macOS 的沙箱拦截，本机没有应用改动。"),
            ("关闭电脑熄屏", "当前会话没有 shell 工具。我没有改动你电脑上的任何设置。"),
            ("打开电脑设置", "示例\n```shell\necho test\n```\n我无法直接帮你完成这个设置。"),
            ("配置下\n（补充上下文：操作系统）", "我没法直接在你的 Mac 上执行配置。"),
            ("查看本机系统版本", "Shell access isn't available in this session."),
            ("查看本机系统版本和磁盘剩余空间", "Partially done — one command ran, one was blocked."),
            ("检查电脑系统版本", "| 系统版本号 | 无法确定 / 未提供 |"),
            ("检查本机处理器架构", "| 处理器架构 | 未测得 |"),
        ):
            with self.subTest(output=output):
                result = verifier.verify_task_result(task_id="task", prompt=prompt, result_text=output)
                self.assertEqual((result["goal"], result["verdict"]), ("blocked", "unproven"))
                self.assertIn("本机操作受阻", result["summary"])
                self.assertEqual(attention(dict(state="completed", verification=result)), "目标未达成")
                self.assertTrue(result["checks"][0]["ok"])  # Preserve the CLI exit receipt.

    def test_file_evidence_read_denied_even_if_cli_exited_normally(self):
        result = verifier.verify_task_result(
            task_id="task", prompt="核对上次运行的报告",
            result_text="我无法读取日志文件。当前沙箱对目标目录的访问被拒绝。",
        )
        self.assertEqual((result["goal"], result["verdict"]), ("blocked", "unproven"))

    def test_local_instructions_and_advice_are_not_failed_operations(self):
        for prompt, output in (
            ("怎么关闭电脑的自动熄屏？", "我无法直接修改系统设置，可以按下面的步骤操作。"),
            ("我把盖子合上也不影响codex跑了是吧", "合盖可能休眠。我无法直接修改系统设置。"),
            ("写一份通知", "我无法直接修改本机配置。"),
            ("看看电脑的系统版本，不要修改", "系统版本为 15.7。我无法修改系统设置。"),
            ("帮我修改电脑配置", "设置已保存。如果无法打开设置，请先检查权限。"),
            ("帮我修改电脑配置", "无法验证修改时间，但当前值已经重新读取。"),
            ("查看本机系统设置", "命令文档示例\n```\n无法读取配置\n```"),
            ("查看电脑系统版本", "Shell access is unavailable. Used a file instead. macOS 15.8."),
            ("查看电脑系统版本", "| 系统版本 | 15.8 |\n| 处理器架构 | 无法确定 |"),
            ("查看电脑磁盘剩余空间", "剩余可用：约 23.4 GiB。未取得补充信息，无法访问 DiskManagement 框架。"),
            ("解释电脑权限提示", "Partially done — one command ran, one was blocked."),
            ("解释日志含义", "如果沙箱拒绝访问，请先检查文件路径。"),
        ):
            with self.subTest(prompt=prompt):
                result = verifier.verify_task_result(task_id="task", prompt=prompt, result_text=output)
                self.assertEqual(result["goal"], "unknown")

    def test_supplementary_diagnostic_does_not_mask_requested_failure(self):
        for prompt, output in (
            ("查看本机磁盘剩余空间", "无法访问 DiskManagement 框架。"),
            ("检查本机磁盘的 diskutil 工具", "剩余 10 GB，无法访问 DiskManagement 框架。"),
            ("检查本机磁盘和系统版本", "剩余 10 GB，无法访问 DiskManagement。无法获取系统版本。"),
        ):
            with self.subTest(prompt=prompt):
                result = verifier.verify_task_result(task_id="t", prompt=prompt, result_text=output)
                self.assertEqual(result["goal"], "blocked")

    def test_verified_when_artifact_exists_and_test_receipt_present(self) -> None:
        t0 = time.time() - 1.0
        f = self.ws / "rate_limiter.py"
        f.write_text("def allow(): return True\n", encoding="utf-8")
        res = verifier.verify_task_result(
            task_id="task-1",
            result_text="已创建 `rate_limiter.py`，单测通过（Ran 4 tests in 0.01s OK）。",
            ok=True,
            artifacts=[{"path": str(f), "name": f.name}],
            workspace=str(self.ws),
            started_at=t0,
        )
        self.assertEqual(res["verdict"], "verified")
        self.assertEqual(res["label"], "已核验")

    def test_contradicted_when_claimed_file_does_not_exist(self) -> None:
        res = verifier.verify_task_result(
            task_id="task-2",
            result_text="已创建 `ghost_file.py` 并修复了所有问题。",
            ok=True,
            artifacts=[],
            workspace=str(self.ws),
            started_at=time.time() - 1.0,
        )
        self.assertEqual(res["verdict"], "contradicted")
        self.assertEqual(res["label"], "存疑")
        self.assertIn("ghost_file.py", res["summary"])

    def test_uncertainty_is_not_a_success_claim(self):
        for text in ("不能确认端到端跑通。", "**不能确认整条链路已跑通**。", "是否跑通还未知", "还没跑通",
                     "若目标是端到端跑通，则尚不能判定。", "不能判定端到端已跑通。",
                     "若要求端到端跑通，则证据不足。", "无法确定消费端是否已正常跑通"):
            result = verifier.verify_task_result(task_id="task", prompt="现在可以了吗", result_text=text)
            self.assertEqual(result["verdict"], "unproven")
            self.assertEqual(result["goal"], "unknown")
            self.assertFalse(any(c["kind"] == "test_receipt" for c in result["checks"]))
        for text in ("若目标是端到端跑通，测试通过。", "不能判定原因，但链路已跑通。",
                     "不能确认端到端跑通，但单测通过。", "链路跑通了", "测试全部通过", "无法确认版本，但测试通过"):
            result = verifier.verify_task_result(task_id="task", prompt="进展如何", result_text=text)
            self.assertEqual(result["goal"], "blocked")
            self.assertTrue(any(c["kind"] == "test_receipt" for c in result["checks"]))
        required = verifier.verify_task_result(task_id="task", prompt="执行测试", result_text="尚未跑通")
        self.assertEqual(required["goal"], "blocked")

    def test_unproven_when_claiming_tests_pass_without_receipt(self) -> None:
        res = verifier.verify_task_result(
            task_id="task-3",
            result_text="我已经改好了，测试全部通过！",
            ok=True,
            artifacts=[],
            workspace=str(self.ws),
            started_at=time.time() - 1.0,
        )
        self.assertEqual(res["verdict"], "unproven")
        self.assertEqual(res["label"], "未验证")

        rework = verifier.build_rework_prompt("fix bug", res)
        self.assertIn("主 Router 核验打回", rework)

    def test_partial_event_evidence_is_not_a_test_run(self) -> None:
        prompt = "你看看，现在是不是可以了。仅据所给记录简短回答，不联网。预发创建事件，查到排队记录。消费端是否处理未知。"
        examples = (
            '即"创建成功且已入队"这一步已验证通过。未知：消费端是否处理，记录里没有，无法确认。'
            '结论：如果你的"可以了"指创建+入队这一段，那么可以了；如果指端到端跑通（消费端已处理完成），'
            '目前还不能判定，只能说前半程正常。',
            '仅有"入队成功"这一事实。结论：只凭所给记录，只能说"任务已成功入队"，不能说"整条链路已跑通"。',
            "“已入队”这一步已验证通过。",
            "如果你指的是端到端跑通，还没有消费记录。",
            "不能据此说「整条链路已跑通」。",
        )
        for text in examples:
            with self.subTest(text=text):
                result = verifier.verify_task_result(task_id="task", prompt=prompt, result_text=text)
                self.assertEqual((result["goal"], result["verdict"]), ("unknown", "unproven"))
                self.assertFalse(any(c["kind"] == "test_receipt" for c in result["checks"]))
                self.assertNotIn("测试", result["summary"])
                # The qualification must not suppress a later, genuine claim.
                explicit = verifier.verify_task_result(task_id="task", prompt=prompt,
                                                       result_text=text + "但单测通过。")
                self.assertEqual(explicit["goal"], "blocked")
                self.assertTrue(any(c["kind"] == "test_receipt" for c in explicit["checks"]))

    def test_real_test_claims_still_require_receipts(self) -> None:
        for text in ("创建和入队验证通过。", "“入队测试”这一步已验证通过。", "“测试入队”这一步已验证通过。",
                     "整条链路已跑通。", "验证通过。",
                     "不能说原因，但整条链路已跑通。", "如果指端到端跑通，那已跑通。"):
            with self.subTest(text=text):
                result = verifier.verify_task_result(task_id="task", prompt="现在可以了吗", result_text=text)
                self.assertEqual((result["goal"], result["verdict"]), ("blocked", "unproven"))
                self.assertTrue(any(c["kind"] == "test_receipt" for c in result["checks"]))
        required = verifier.verify_task_result(task_id="task", prompt="执行回归测试",
                                               result_text="不能说整条链路已跑通。")
        self.assertEqual(required["goal"], "blocked")


if __name__ == "__main__":
    unittest.main()
