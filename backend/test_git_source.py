from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import git_source
import server
from engine import Engine


class GitTriggerSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name) / "git_triggers.json"
        self.src = git_source.GitTriggerSource(state_path=self.state)

    def test_github_and_enterprise_config_persistence_and_token_redaction(self) -> None:
        gh = self.src.update_config("github", {
            "enabled": True,
            "repos": "chenyu-dev25/final-agent, owner/other",
            "token": "ghp_secret123",
            "defaultRuntime": "claude",
            "events": {"ciFailures": True},
        })
        self.assertTrue(gh["enabled"])
        self.assertEqual(gh["repos"], ["chenyu-dev25/final-agent", "owner/other"])
        self.assertTrue(gh["hasToken"])
        self.assertNotIn("token", gh)
        self.assertEqual(gh["defaultRuntime"], "claude")
        self.assertTrue(gh["events"]["ciFailures"])

        eg = self.src.update_config("enterprise_git", {
            "enabled": True,
            "provider": "gitlab",
            "baseUrl": "https://gitlab.com/",
            "repos": ["example-org/demo-project"],
            "token": "glpat_enterprise",
            "defaultRuntime": "codex",
        })
        self.assertTrue(eg["enabled"])
        self.assertEqual(eg["baseUrl"], "https://gitlab.com")
        self.assertEqual(eg["repos"], ["example-org/demo-project"])
        self.assertTrue(eg["hasToken"])
        self.assertNotIn("token", eg)

        # Reload from disk and verify persistence
        reloaded = git_source.GitTriggerSource(state_path=self.state)
        self.assertTrue(reloaded.get_config("github")["hasToken"])
        self.assertEqual(reloaded.get_config("enterprise_git")["repos"], ["example-org/demo-project"])

    def test_inbox_tier_excludes_git_metadata_but_preserves_context_for_worker(self):
        engine = Engine()
        with patch.multiple(server, _git_source=self.src, _engine=engine,
                            _pin_runtime=Mock(return_value=True), _enqueue_launch=Mock()), \
                patch("tier_router.classify_with_squilla", return_value=None) as classify:
            for kind, number, source in (("Issue", "#1", "github"), ("PR", "#2", "github"),
                                         ("MR", "!3", "enterprise_git")):
                title = "帮我查一下文档位置"
                snippet = f"[{kind} {number}] {title}"
                url = "https://github.com/demo/example"
                self.src._state["cached_candidates"] = [dict(
                    id=kind, source=source, kind=kind, title=title, snippet=snippet,
                    text=f"{snippet}\n用户手册\n{url}", url=url, groupName="审查脚本")]
                receipt = server.handle_execute_git_candidate(
                    kind, runtime="pi", note="只给链接", tier_models={"fast": "demo/light"})
                request = title if kind == "Issue" else f"{kind} {title}"
                classify.assert_called_with(f"{request}\n用户手册\n只给链接")
                self.assertEqual((receipt["tier"], receipt["model"]), ("fast", "demo/light"))
                task = engine.get(receipt["task_id"])
                self.assertIn(url, task.text)
                self.assertIn("只给链接", task.text)
                self.assertIn("请勿自动向远端仓库", task.text)

    def test_candidate_actions_and_prompt_builder(self) -> None:
        self.src._state["cached_candidates"] = [{
            "id": "gh-owner-repo-42",
            "source": "github",
            "sourceLabel": "GitHub",
            "kind": "PR",
            "number": 42,
            "status": "pending",
            "sender": "alice",
            "groupName": "owner/repo",
            "title": "Fix race condition",
            "url": "https://github.com/owner/repo/pull/42",
            "text": "[PR #42] Fix race condition",
            "snippet": "[PR #42] Fix race condition",
            "timestamp": 1796700000000,
        }]
        c = self.src.get_candidate("gh-owner-repo-42")
        self.assertIsNotNone(c)
        title, prompt = self.src.build_execution_prompt(c, note="重点看锁顺序")
        self.assertIn("GitHub", title)
        self.assertIn("重点看锁顺序", prompt)
        self.assertIn("https://github.com/owner/repo/pull/42", prompt)

        updated = self.src.mark_ignored("gh-owner-repo-42")
        self.assertEqual(updated["status"], "ignored")
        updated2 = self.src.mark_confirmed("gh-owner-repo-42", task_id="T-9", runtime="codex", note="ok")
        self.assertEqual(updated2["status"], "confirmed")
        self.assertEqual(updated2["taskId"], "T-9")


if __name__ == "__main__":
    unittest.main()
