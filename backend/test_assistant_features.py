from __future__ import annotations

import unittest

import assistant_features as af


class AssistantFeaturesTests(unittest.TestCase):
    def test_inbox_triage_classifies_high_normal_and_noise(self) -> None:
        p_high = af.classify_candidate_priority({"source": "local_inbox", "mentioned": True, "text": "帮我看下这个报错"})
        self.assertEqual(p_high["priority"], "high")

        p_noise = af.classify_candidate_priority({"source": "local_inbox", "direct": False, "mentioned": False, "text": "收到，谢谢！"})
        self.assertEqual(p_noise["priority"], "noise")

        p_gh = af.classify_candidate_priority({"source": "github", "sourceLabel": "GitHub", "text": "[PR #12] Fix bug"})
        self.assertEqual(p_gh["priority"], "high")

        p_norm = af.classify_candidate_priority({"source": "local_inbox", "direct": False, "mentioned": False, "text": "大家今天下午三点同步一下下周排期"})
        self.assertEqual(p_norm["priority"], "normal")

    def test_reply_draft_and_digest(self) -> None:
        draft = af.build_reply_draft(
            task_text="排查参数注入",
            result_text="### 根因\n- oo_node 参数未透传\n- 已修复并补充单测",
            ok=True,
            verification={"verdict": "verified"},
        )
        self.assertIn("已本地核验", draft)
        self.assertIn("oo_node", draft)

        dig = af.build_digest(
            inbox_data={"candidates": [
                {"status": "pending", "priority": "high", "sourceLabel": "本地收件箱", "sender": "alice", "groupName": "测试群", "snippet": "生产报错"},
                {"status": "pending", "priority": "noise", "sourceLabel": "本地收件箱", "sender": "bob", "groupName": "测试群", "snippet": "收到"},
            ]},
            tasks=[{"id": "task-1", "state": "running", "text": "排查报错"}],
            memory_snap={"skills": [{"name": "s1"}], "episodeCount": 3},
        )
        self.assertEqual(dig["highCount"], 1)
        self.assertEqual(dig["noiseCount"], 1)
        self.assertIn("工作面简报", dig["markdown"])
        self.assertIn("生产报错", dig["markdown"])


if __name__ == "__main__":
    unittest.main()
