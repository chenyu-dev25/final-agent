from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import hermes_memory


class HermesMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.mem = hermes_memory.HermesMemory(base_dir=Path(self._tmp.name) / ".fa")

    def test_markdown_persistence_and_deduplication(self) -> None:
        self.assertTrue(self.mem.append_user_preference("之后有改动直接 push 到 main"))
        self.assertFalse(self.mem.append_user_preference("之后有改动直接 push 到 main"))
        self.assertIn("之后有改动直接 push 到 main", self.mem.read_user_md())

        self.assertTrue(self.mem.append_memory_fact("示例平台用户群对应仓库 example-org/demo-app"))
        self.assertIn("example-org/demo-app", self.mem.read_memory_md())

    def test_curate_extracts_preferences_records_episode_and_fts5_recalls(self) -> None:
        res = self.mem.curate_from_turn(
            user_text="记住以后涉及本地收件箱消息绝不要自动回复群聊，默认派给 Codex 排查",
            assistant_text="已记录你的偏好：本地收件箱保持只读，默认派给 Codex。",
            task_id="task-0009",
            runtime="codex",
            verdict="verified",
        )
        self.assertTrue(res["episodeId"] > 0)
        self.assertGreaterEqual(len(res["addedPreferences"]), 1)
        self.assertIn("绝不要自动回复群聊", self.mem.read_user_md())

        hits = self.mem.search_episodes("Codex")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["task_id"], "task-0009")

    def test_skill_evolution_and_targeted_matching(self) -> None:
        sk = self.mem.upsert_skill(
            name="示例参数排查",
            description="排查示例平台 demoSearch 参数未注入问题",
            triggers=["示例", "demoSearch", "参数注入"],
            body="1. 打开 demoSearch 链接\n2. 检查 requestKey 与 oo_node 参数",
            increment_uses=True,
        )
        self.assertEqual(sk["uses"], 1)
        matched = self.mem.match_skills("帮我看下示例的 demoSearch 链接参数没注入")
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["name"], "示例参数排查")

        ctx = self.mem.build_prompt_context("示例 demoSearch")
        self.assertIn("USER.md", ctx)
        self.assertIn("示例参数排查", ctx)

        self.assertTrue(self.mem.delete_skill(sk["slug"]))
        self.assertEqual(len(self.mem.list_skills()), 0)


if __name__ == "__main__":
    unittest.main()
