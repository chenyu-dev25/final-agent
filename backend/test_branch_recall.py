"""Recorded evidence and source lookup using synthetic local histories."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import agent_sessions
import branch_recall


class BranchRecallTests(unittest.TestCase):
    now = datetime.fromisoformat("2026-12-14T16:30:00+08:00")
    then = "2026-12-14T06:00:00Z"
    later = "2026-12-14T07:00:00Z"

    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp)
        self.roots = {
            "codex": self.root / "codex",
            "claude_code": self.root / "claude",
            "pi": self.root / "pi",
            "dsh": self.root / "dsh",
        }
        self.enterContext(patch.object(
            agent_sessions, "_agent_roots",
            return_value=[(agent, agent, [root]) for agent, root in self.roots.items()],
        ))

    def _log(self, agent, sid, *records):
        root = self.roots[agent]
        if agent == "dsh":
            root = root / "workspace" / "sessions"
        root.mkdir(parents=True, exist_ok=True)
        if agent == "dsh":
            path = root / f"{sid}.json"
            path.write_text(json.dumps({"record": records[0]}, ensure_ascii=False), encoding="utf-8")
        else:
            path = root / f"{sid}.jsonl"
            path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in records), encoding="utf-8")
        return path

    def _codex(self, sid, topic, when=None, branch="", extra=()):
        when = when or self.then
        return self._log(
            "codex", sid,
            {"type": "session_meta", "timestamp": when,
             "payload": {"id": sid, "cwd": "/repo/synthetic", "git": {"branch": branch}}},
            self._codex_item("message", when, role="user", content=topic),
            *extra,
        )

    @staticmethod
    def _codex_item(kind, when, **payload):
        return {"type": "response_item", "timestamp": when, "payload": {"type": kind, **payload}}

    def _search(self, query, **kwargs):
        return branch_recall.search(query, now=self.now, **kwargs)

    def test_recognizes_history_without_capturing_git_operations_or_general_questions(self):
        for text in (
            "我下午跑的那个问题，分支在哪里",
            "查找今天下午的分支",
            "查找昨天的分支",
            "今天下午关于鉴权的分支在哪",
            "Where is the branch for that task I ran this afternoon?",
        ):
            with self.subTest(text=text):
                self.assertTrue(branch_recall.is_branch_query(text))
        for text in (
            "当前分支是什么",
            "怎么查看 Git 分支",
            "帮我把下午那个分支删除？",
            "下午那个问题在哪个分支，找到后帮我切换过去",
            "请跑昨天的测试",
        ):
            with self.subTest(text=text):
                self.assertFalse(branch_recall.is_branch_query(text))

    def test_cross_agent_metadata_tools_and_reported_claims_have_viewer_references(self):
        self._codex("codex-1", "检查付款鉴权", branch="fix/codex-auth")
        self._log(
            "claude_code", "claude-1",
            {"type": "user", "timestamp": self.then, "sessionId": "claude-1", "cwd": "/repo/claude",
             "gitBranch": "fix/claude-auth", "message": {"content": [{"type": "text", "text": "修复付款鉴权"}]}},
        )
        self._log(
            "pi", "pi-1",
            {"type": "session", "id": "pi-1", "cwd": "/repo/pi", "timestamp": self.then},
            {"type": "message", "message": {"timestamp": 1797228000000, "role": "user",
                                           "content": "付款鉴权工具检查"}},
            {"type": "message", "timestamp": self.later, "message": {"role": "assistant", "content": [
                {"type": "toolCall", "id": "cli-1", "name": "bash",
                 "arguments": {"command": "git status --short --branch"}},
            ]}},
            {"type": "message", "timestamp": self.later, "message": {"role": "toolResult", "toolCallId": "cli-1",
             "content": [{"type": "text", "text": "## fix/pi-auth...origin/fix/pi-auth\n M file"}]}},
        )
        self._log(
            "dsh", "dsh-1",
            {"id": "dsh-1", "cwd": "/repo/dsh", "messages": [
                {"role": "user", "timestamp": self.then, "content": "检查付款鉴权环境"},
                {"role": "assistant", "timestamp": self.later, "content": "当前分支是 `fix/dsh-auth`。"},
            ]},
        )
        results = self._search("今天下午关于「付款鉴权」的分支在哪")
        self.assertEqual({r["agent"]: r["branch"] for r in results}, {
            "codex": "fix/codex-auth", "claude_code": "fix/claude-auth",
            "pi": "fix/pi-auth", "dsh": "fix/dsh-auth",
        })
        self.assertEqual(results[0]["evidence"], "Git 命令输出")
        for row in results:
            source = agent_sessions.read_session_log(row["url"])
            self.assertIsNotNone(source)
            self.assertEqual(source["session_id"], row["session_id"])
            self.assertIn(row["workspace"], {"/repo/synthetic", "/repo/claude", "/repo/pi", "/repo/dsh"})

    def test_filters_on_event_time_in_local_afternoon_regardless_of_mtime(self):
        today = self._codex("today", "鉴权检查", branch="fix/today")
        os.utime(today, (1, 1))
        self._codex("yesterday", "鉴权检查", "2026-12-13T06:00:00Z", "fix/yesterday")
        self._codex("morning", "鉴权检查", "2026-12-14T03:59:59Z", "fix/morning")
        self._codex("future", "鉴权检查", "2026-12-14T09:00:00Z", "fix/future")
        self._codex("unrelated", "调试渲染", branch="fix/unrelated")
        self.assertEqual([item["branch"] for item in self._search("今天下午关于鉴权的分支在哪")], ["fix/today"])
        self.assertEqual([item["branch"] for item in self._search("昨天修过的鉴权问题在哪个分支？")], ["fix/yesterday"])
        self.assertEqual([item["branch"] for item in self._search("今天上午鉴权检查的分支名叫啥")], ["fix/morning"])
        self.assertEqual(self._search("今天下午关于不存在的标签的分支在哪"), [])
        self.assertEqual(len(self._search("查找今天下午的分支", limit=1)), 1)

    def test_git_output_beats_earlier_metadata_but_keeps_distinct_workspaces(self):
        self._codex(
            "codex-git", "排查库存", branch="main",
            extra=(
                self._codex_item("function_call", self.later, name="exec_command", call_id="one",
                                 arguments=json.dumps({"cmd": "git branch --show-current"})),
                self._codex_item("function_call", self.later, name="exec_command", call_id="two",
                                 arguments=json.dumps({"cmd": "git -C /repo/isolated symbolic-ref HEAD"})),
                self._codex_item("function_call_output", self.later, call_id="two", output="refs/heads/fix/isolated"),
                self._codex_item("function_call_output", self.later, call_id="one",
                                 output="Chunk ID: abc\nWall time: 0.1 seconds\nProcess exited with code 0\nFinal output:\nfix/inventory"),
            ),
        )
        rows = self._search("查找今天下午的分支")
        self.assertEqual({(row["workspace"], row["branch"]) for row in rows},
                         {("/repo/synthetic", "fix/inventory"), ("/repo/isolated", "fix/isolated")})

    def test_ignores_guesses_unpaired_output_errors_missing_timestamps_and_recall_echoes(self):
        self._codex(
            "weak-1", "检查库存，试一下 `fix/user-suggestion`",
            extra=(
                self._codex_item("message", self.then, role="assistant", content="建议当前分支是 `fix/guess`。"),
                self._codex_item("function_call_output", self.later, call_id="unpaired", output="fix/unpaired"),
                self._codex_item("function_call", self.later, name="exec_command", call_id="failed",
                                 arguments=json.dumps({"cmd": "git branch --show-current"})),
                self._codex_item("function_call_output", self.later, call_id="failed",
                                 output="Process exited with code 128\nOutput:\nfix/failed"),
                self._codex_item("message", self.later, role="user", content="今天下午我的分支在哪里？"),
                self._codex_item("message", self.later, role="assistant", content="当前分支是 `fix/echo`。"),
            ),
        )
        self._log("dsh", "untimed",
                  {"id": "untimed", "cwd": "/repo/dsh", "gitBranch": "fix/untimed", "messages": []})
        self.assertEqual(self._search("今天下午分支在哪里"), [])

    def test_recalled_topic_comes_from_the_matching_turn_of_a_continued_session(self):
        self._log(
            "claude_code", "continued",
            {"type": "user", "timestamp": "2026-12-13T07:00:00Z", "sessionId": "continued",
             "cwd": "/repo/first", "gitBranch": "main", "message": {"content": "初始任务"}},
            {"type": "user", "timestamp": self.then, "sessionId": "continued",
             "cwd": "/repo/second", "gitBranch": "fix/payment", "message": {"content": "整理付款接口"}},
        )
        rows = self._search("今天下午关于付款接口的分支在哪")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["workspace"], "/repo/second")
        self.assertEqual(rows[0]["branch"], "fix/payment")
        self.assertEqual(rows[0]["title"], "整理付款接口")


if __name__ == "__main__":
    unittest.main()
