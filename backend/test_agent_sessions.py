"""Tests for cross-agent session URI parsing, fast lookup, and external session takeover."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent_sessions
from engine import Engine
from orchestrator_tools import OrchestratorHost


class SessionRefParseTests(unittest.TestCase):
    def test_codex_uris_and_commands(self) -> None:
        uid = "c438e7ba-ca8b-5341-9ab6-47891a1a98ed"
        self.assertEqual(
            agent_sessions.parse_session_ref(f"codex://threads/{uid}"),
            ("codex", uid),
        )
        self.assertEqual(
            agent_sessions.parse_session_ref(f"codex://sessions/{uid}"),
            ("codex", uid),
        )
        self.assertEqual(
            agent_sessions.parse_session_ref(f"codex resume {uid}"),
            ("codex", uid),
        )
        self.assertEqual(
            agent_sessions.parse_session_ref(
                f"/Users/demo/.codex/sessions/2026/12/03/rollout-2026-12-03T19-13-36-{uid}.jsonl"
            ),
            ("codex", uid),
        )

    def test_claude_uris_and_commands(self) -> None:
        uid = "28f16e38-0940-5398-84d4-bfa4ce62fcfc"
        self.assertEqual(
            agent_sessions.parse_session_ref(f"claude://sessions/{uid}"),
            ("claude_code", uid),
        )
        self.assertEqual(
            agent_sessions.parse_session_ref(f"claude://threads/{uid}"),
            ("claude_code", uid),
        )
        self.assertEqual(
            agent_sessions.parse_session_ref(f"claude-code://{uid}"),
            ("claude_code", uid),
        )
        self.assertEqual(
            agent_sessions.parse_session_ref(f"claude --resume {uid}"),
            ("claude_code", uid),
        )
        self.assertEqual(
            agent_sessions.parse_session_ref(f"claude -r {uid}"),
            ("claude_code", uid),
        )
        self.assertEqual(
            agent_sessions.parse_session_ref(f"https://claude.ai/code/{uid}"),
            ("claude_code", uid),
        )
        self.assertEqual(
            agent_sessions.parse_session_ref(
                f"/Users/demo/.claude/projects/-Users-demo-proj/{uid}.jsonl"
            ),
            ("claude_code", uid),
        )

    def test_viewer_url_and_agent_aliases(self) -> None:
        uid = "28f16e38-0940-5398-84d4-bfa4ce62fcfc"
        self.assertEqual(
            agent_sessions.parse_session_ref(f"http://127.0.0.1:8765/session/claude_code/{uid}"),
            ("claude_code", uid),
        )
        self.assertEqual(agent_sessions.normalize_agent_id("claude"), "claude_code")
        self.assertEqual(agent_sessions.normalize_agent_id("Claude Code"), "claude_code")


class SessionLookupAndTakeoverTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.codex_dir = self.root / ".codex" / "sessions" / "2026" / "12" / "03"
        self.claude_dir = self.root / ".claude" / "projects" / "-Users-demo-proj"
        self.codex_dir.mkdir(parents=True)
        self.claude_dir.mkdir(parents=True)

        self.codex_uid = "c438e7ba-ca8b-5341-9ab6-47891a1a98ed"
        self.codex_file = self.codex_dir / f"rollout-2026-12-03T19-13-36-{self.codex_uid}.jsonl"
        self.codex_file.write_text(
            "\n".join([
                json.dumps({"type": "session_meta", "payload": {"id": self.codex_uid, "cwd": "/tmp/ni-h"}}),
                json.dumps({
                    "type": "response_item",
                    "payload": {"type": "message", "role": "user", "content": "帮我看看 huggingface 最近有什么 agent 论文"},
                }),
                json.dumps({
                    "type": "response_item",
                    "payload": {"type": "message", "role": "assistant", "content": "好的，准备检索 Hugging Face 最新 Agent 论文。"},
                }),
            ]),
            encoding="utf-8",
        )

        self.claude_uid = "28f16e38-0940-5398-84d4-bfa4ce62fcfc"
        self.claude_file = self.claude_dir / f"{self.claude_uid}.jsonl"
        self.claude_file.write_text(
            "\n".join([
                json.dumps({
                    "type": "user",
                    "sessionId": self.claude_uid,
                    "cwd": "/tmp/claude-proj",
                    "message": {"content": "帮我重构 auth.py 里的 JWT 校验"},
                }),
                json.dumps({
                    "type": "assistant",
                    "sessionId": self.claude_uid,
                    "cwd": "/tmp/claude-proj",
                    "message": {"content": "我先读取 auth.py 并列出改造点。"},
                }),
            ]),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _fake_roots(self):
        return [
            ("codex", "Codex", [self.root / ".codex" / "sessions"]),
            ("claude_code", "Claude Code", [self.root / ".claude" / "projects"]),
        ]

    def test_direct_large_rollout_keeps_scan_cap_and_checks_header(self) -> None:
        uri = f"codex://threads/{self.codex_uid}"
        with mock.patch.object(agent_sessions, "_agent_roots", side_effect=self._fake_roots), \
             mock.patch.object(agent_sessions, "_MAX_FILE_BYTES", 100):
            self.assertEqual(agent_sessions._iter_session_files("codex"), [])
            self.assertEqual(agent_sessions.read_session_log(uri)["session_id"], self.codex_uid)
            resumed = self.codex_file.with_name(self.codex_file.stem + "_" + self.claude_uid + ".jsonl")
            self.codex_file.rename(resumed)
            self.assertEqual(agent_sessions.find_session_file(uri)[2], resumed)
            self.assertIsNone(agent_sessions.find_session_file(self.claude_uid, "codex"))
            self.assertIsNone(agent_sessions.find_session_file(self.claude_uid, "claude_code"))
            with mock.patch.object(agent_sessions, "_MAX_DIRECT_CODEX_BYTES", 110):
                self.assertIsNone(agent_sessions.find_session_file(uri))
            resumed.write_text(resumed.read_text().replace(self.codex_uid, self.claude_uid))
            self.assertIsNone(agent_sessions.find_session_file(uri))

    def test_fast_lookup_codex_and_claude_uris(self) -> None:
        with mock.patch.object(agent_sessions, "_agent_roots", side_effect=self._fake_roots):
            log_codex = agent_sessions.read_session_log(f"codex://threads/{self.codex_uid}")
            self.assertIsNotNone(log_codex)
            self.assertEqual(log_codex["agent"], "codex")
            self.assertEqual(log_codex["session_id"], self.codex_uid)
            self.assertEqual(log_codex["cwd"], "/tmp/ni-h")
            self.assertEqual(len(log_codex["turns"]), 2)

            log_claude = agent_sessions.read_session_log(f"claude://sessions/{self.claude_uid}")
            self.assertIsNotNone(log_claude)
            self.assertEqual(log_claude["agent"], "claude_code")
            self.assertEqual(log_claude["session_id"], self.claude_uid)
            self.assertEqual(log_claude["cwd"], "/tmp/claude-proj")
            self.assertEqual(len(log_claude["turns"]), 2)

            # Search by CLI resume command also fast-paths directly to the Claude session
            res = agent_sessions.search_sessions(f"claude --resume {self.claude_uid}")
            self.assertEqual(res["total_matched"], 1)
            self.assertEqual(res["sessions"][0]["session_id"], self.claude_uid)
            self.assertEqual(res["sessions"][0]["agent"], "claude_code")

    def test_accept_external_session_creates_task_with_handoff_context(self) -> None:
        eng = Engine()
        launched: list[str] = []
        relayed: list[tuple[str, str]] = []
        host = OrchestratorHost(
            engine=eng,
            enqueue_launch=lambda tid: launched.append(tid),
            relay_fn=lambda text, kind="answer", req=None: relayed.append((kind, text)),
            emit_delivery_fn=lambda *a, **kw: None,
            stop_fn=lambda tid, req=None: None,
            runtime_name="pi",
            current_trigger_id="req-ext-1",
            current_text=f"帮我把 codex://threads/{self.codex_uid} 在左边建个任务接着做",
        )
        out = host.execute("orchestrator_route", {
            "decisions": [{
                "kind": "accept",
                "trigger_id": "req-ext-1",
                "title": "检索 Hugging Face 近期 Agent 相关论文",
                "target_runtime": "codex",
                "tier": "standard",
                "routing_reason": "外部 Codex 会话接续调研",
                "note": f"原 Codex 会话 {self.codex_uid}（cwd: /tmp/ni-h）：检索 Hugging Face 最新 Agent 论文并按时间整理重点。",
                "acknowledgement": "已在左侧建立任务并由 Codex 接续执行。",
            }]
        })
        res = out["results"][0]
        self.assertEqual(res["decision"], "accept")
        tid = res["ticket_id"]
        self.assertEqual(launched, [tid])
        task = eng.get(tid)
        self.assertEqual(task.runtime, "codex")
        self.assertTrue(task.text.startswith("检索 Hugging Face 近期 Agent 相关论文"))
        self.assertIn("【接续上下文】", task.text)
        self.assertIn("/tmp/ni-h", task.text)


if __name__ == "__main__":
    unittest.main()
