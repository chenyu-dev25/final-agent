from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch
from dataclasses import replace
from pathlib import Path

from engine import Engine
from supervision import delivery_guidance, review, stagnation
from verifier import verify_task_result


def finished(*, instruction="整理项目", output="交付总结", model="", actual="", artifacts=None, ok=True):
    engine = Engine()
    task = engine.create(instruction, model=model, runtime="pi")
    engine.report(task.id, ok, output, artifacts=artifacts, round_request=instruction, actual_model=actual)
    return engine.finished_round(task.id, 0)


class SupervisionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("engine.runtime_policy.allowed", return_value=True))

    def test_inline_records_are_not_instructions_to_search_the_workspace(self):
        for question in ("仅据所给记录回答。测试环境只收到文件。", "只根据以下数据分析原因。", "仅依据提供的材料判断。"):
            self.assertIn("直接依据消息作答", delivery_guidance(question))
        for question in ("读取 input.md 后生成报告", "请去查昨天下午的分支", "你好"):
            self.assertNotIn("直接依据消息作答", delivery_guidance(question))

    def test_confirmed_named_artifact_and_model_use_recorded_evidence(self) -> None:
        instruction = "读取 `input.md` 后导出报告为 `reports/最终 结果.pdf`。"
        task = finished(
            instruction=instruction, model="cheap-model", actual="cheap-model",
            artifacts=[{"relative_path": "reports/最终 结果.pdf", "size": 5}],
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "最终 结果.pdf"
            path.write_bytes(b"proof")
            verification = verify_task_result(
                task_id=task.id, result_text=task.result, artifacts=[{"path": str(path)}],
            )
        result = review(task, instruction, verification)
        self.assertEqual(result["status"], "checked")
        self.assertEqual(result["requested_files"], ["reports/最终 结果.pdf"])
        self.assertEqual({check["kind"] for check in result["checks"]}, {"model", "requested_file", "artifact"})
        self.assertNotIn("任务成功", result["summary"])

    def test_missing_requested_output_is_not_excused_by_another_artifact_or_worker_claim(self) -> None:
        instruction = "Please save the report as report.md."
        task = finished(
            instruction=instruction,
            output="Created report.md",
            artifacts=[{"path": "different.md", "size": 100}],
        )
        result = review(task, instruction, {"verdict": "verified", "checks": [
            {"kind": "artifact", "severity": "verified", "ok": True, "detail": "different.md"},
        ]})
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["requested_files"], ["report.md"])
        self.assertIn("report.md", result["reasons"][0])

    def test_exact_subdirectory_required_when_given(self) -> None:
        instruction = "写入 `deliveries/output.csv`"
        task = finished(instruction=instruction, artifacts=[{"path": "other/output.csv", "size": 100}])
        self.assertEqual(review(task, instruction, None)["status"], "needs_review")

    def test_input_reference_negation_and_unsupported_path_are_not_output_requests(self) -> None:
        for instruction in (
            "Read existing.md and summarize it.",
            "Do not create old.md. 仅总结问题。",
            "不要再生成 `草稿.md`，只给结论。",
            "保存到 `../outside.md` 或 `/tmp/outside.md`。",
            "打开 `assets/example.md` 并查看第三段。",
        ):
            with self.subTest(instruction=instruction):
                self.assertEqual(review(finished(instruction=instruction), instruction, None)["requested_files"], [])

    def test_model_mismatch_failed_executor_and_contradicted_checks_surface(self) -> None:
        task = finished(output="could not finish", ok=False, model="expected", actual="actual")
        verification = {
            "taskId": task.id,
            "verdict": "contradicted",
            "checks": [{"kind": "test_receipt", "ok": False, "severity": "contradicted", "detail": "失败回执"}],
        }
        result = review(task, task.text, verification)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual({check["kind"] for check in result["checks"]}, {"execution", "model", "test_receipt"})
        self.assertIn("失败回执", result["reasons"])
        self.assertNotIn("could not finish", repr(result))

    def test_empty_output_requires_review_but_present_artifact_is_output(self) -> None:
        empty = finished(output=" \n ", artifacts=[])
        self.assertEqual(review(empty, empty.text, None)["status"], "needs_review")
        artifact = finished(output="", artifacts=[{"path": "result.md", "size": 10}])
        self.assertEqual(review(artifact, artifact.text, None)["status"], "unverified")
        zero_byte = finished(output="", artifacts=[{"path": "result.md", "size": 0}])
        self.assertEqual(review(zero_byte, zero_byte.text, None)["status"], "needs_review")

    def test_exit_only_missing_model_or_older_receipt_is_unverified(self) -> None:
        task = finished(model="expected")
        exit_only = verify_task_result(task_id=task.id, result_text=task.result)
        self.assertEqual(exit_only["verdict"], "verified")
        self.assertEqual(review(task, task.text, exit_only)["status"], "unverified")
        absent = review(task, task.text, None)
        self.assertEqual(absent["status"], "unverified")
        another_task = review(task, task.text, {"taskId": "old", "verdict": "contradicted"})
        self.assertEqual(another_task["status"], "unverified")
        legacy = replace(task, round_artifacts={})
        self.assertEqual(review(legacy, "生成 report.md", None)["status"], "unverified")

    def test_earlier_round_review_uses_its_own_reports_and_manifest(self) -> None:
        engine = Engine()
        task = engine.create("生成 first.md", runtime="pi", model="planned")
        engine.report(task.id, True, "已处理", artifacts=[], actual_model="fallback")
        engine.append(task.id, "生成 first.md")
        engine.claim_round(task.id)
        engine.report(task.id, True, "已处理", artifacts=[{"path": "first.md", "size": 4}], actual_model="planned")
        first = engine.finished_round(task.id, 0)
        result = review(first, first.text, None)
        self.assertEqual(result["status"], "needs_review")
        self.assertTrue(any("fallback" in reason for reason in result["reasons"]))
        self.assertTrue(any("first.md" in reason for reason in result["reasons"]))

    def test_stagnation_requires_same_consecutive_instruction_and_result_without_artifacts(self) -> None:
        engine = Engine()
        task = engine.create("重新检查", runtime="pi")
        for round_no in range(3):
            if round_no:
                self.assertIsNotNone(engine.append(task.id, "重新检查"))
                engine.claim_round(task.id)
            engine.report(task.id, True, "仍在排查", artifacts=[], round_request="重新检查")
        rounds = [engine.finished_round(task.id, n) for n in range(3)]
        self.assertEqual(stagnation(rounds)["rounds"], [0, 1, 2])
        self.assertIsNone(stagnation(rounds[1:]))
        self.assertIsNone(stagnation([rounds[0], rounds[0], rounds[2]]))
        self.assertIsNone(stagnation([*rounds[:2], replace(rounds[2], result="找到原因")]))
        self.assertIsNone(stagnation([
            *rounds[:2], replace(rounds[2], round_artifacts={2: [{"path": "result.md"}]}),
        ]))


if __name__ == "__main__":
    unittest.main()
