"""离线验证任务执行器。仅启动临时替身，不调用本机 Agent。"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import adapters


class ExtraRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # The user's runtime allow-list must not hide a fake binary under test.
        self.enterContext(patch.dict(os.environ, HOME=str(self.root)))
        self.cli = self.root / "fake"
        self.adapter = adapters.PiAdapter(timeout=5)
        self.resolve = self.enterContext(patch.object(adapters, "resolve_runtime_bin", return_value=str(self.cli)))

    def test_probe_roles(self):
        agents = ("pi", "claude", "codex", "dsh", "gemini", "opencode", "aider", "antigravity")
        self.assertEqual(adapters.AGENT_RUNTIMES, agents)
        with patch.object(adapters, "_probe_cache", {}), patch.object(adapters, "_probe_last_at", 0), \
             patch.object(adapters, "_find_binary", return_value=None):
            items = adapters.probe_all_runtimes(deep=False)["runtimes"]
            self.assertEqual({item["id"] for item in items if item["kind"] == "tool"}, {"gh"})
            self.assertEqual({item["id"] for item in items if item["kind"] == "agent"}, set(agents))
            self.assertEqual([item["id"] for item in adapters.detect_runtimes()], list(agents))

    def test_commands_are_noninteractive_without_auto_approval(self):
        prompt = "--yolo\n$(echo test)"
        expected = {
            "dsh": ["headless", "--json", "--", prompt],
            "gemini": ["--approval-mode", "default", "--output-format", "stream-json", "--prompt=" + prompt],
            "opencode": ["run", "--format", "json", "--", prompt],
            "aider": ["--no-pretty", "--no-stream", "--no-git", "--no-check-update",
                      "--no-restore-chat-history", "--message=" + prompt],
        }
        for rt, args in expected.items():
            with self.subTest(rt=rt):
                cmd = self.adapter._command(prompt, "old-session", str(self.root), runtime=rt)
                self.assertEqual(cmd, [str(self.cli), *args])
                self.resolve.assert_called_with(rt)

    def test_missing_tools_and_invalid_session_never_launch(self):
        with patch("adapters.subprocess.Popen") as popen:
            for rt, sid in (("gh", ""), ("git-cli", ""), ("dsh", "--flag"), ("opencode", "../bad"),
                            ("gemini", "latest"), ("gemini", "1"), ("aider", "old-session")):
                result = self.adapter.run("test", "sid", str(self.root), runtime=rt, native_session=sid)
                self.assertFalse(result.ok, (rt, sid))
            self.resolve.return_value = None
            for rt in ("dsh", "gemini", "opencode", "aider"):
                result = self.adapter.run("test", "sid", str(self.root), runtime=rt)
                self.assertFalse(result.ok)
                self.assertIn(rt, result.output)
            popen.assert_not_called()

    def invoke(self, rt, events, code=0, sid=""):
        output = "\n".join(json.dumps(e) if isinstance(e, dict) else e for e in events)
        self.cli.write_text("#!/bin/sh\ncat <<'END'\n" + output + f"\nEND\nexit {code}\n")
        self.cli.chmod(0o700)
        self.sessions, self.deltas = [], []
        return self.adapter.run("test", "fa-session", str(self.root), runtime=rt, native_session=sid,
                                on_session=self.sessions.append, on_delta=self.deltas.append)

    def test_only_assistant_output_and_exact_resume(self):
        cases = {
            "dsh": ("--session-id", "session-dsh", [
                {"type": "session", "sessionId": "session-dsh"},
                {"type": "thinking", "text": "hidden"},
                {"type": "text", "text": "draft"},
                {"type": "final", "text": "done"},
            ]),
            "gemini": ("--resume", "gemini-id", [
                {"type": "init", "session_id": "gemini-id"},
                {"type": "message", "role": "user", "content": "hidden"},
                {"type": "message", "role": "assistant", "content": "do", "delta": True},
                {"type": "message", "role": "assistant", "content": "ne", "delta": True},
                {"type": "result", "status": "success"},
            ]),
            "opencode": ("--session", "ses_opencode", [
                {"type": "step_start", "sessionID": "ses_opencode"},
                {"type": "reasoning", "part": {"text": "hidden"}},
                {"type": "text", "sessionID": "ses_opencode", "part": {"text": "done"}},
                {"type": "step_finish", "part": {"reason": "stop"}},
            ]),
        }
        for rt, (flag, sid, events) in cases.items():
            with self.subTest(rt=rt):
                result = self.invoke(rt, ["hidden startup", *events])
                self.assertTrue(result.ok, result.output)
                self.assertEqual(result.output, "done")
                self.assertEqual("".join(self.deltas), "draft" if rt == "dsh" else "done")
                self.assertEqual(self.sessions, [sid])
                cmd = self.adapter._command("followup", "fa-session", str(self.root), runtime=rt, native_session=sid)
                self.assertEqual(cmd[cmd.index(flag) + 1], sid)
                self.assertNotIn("fa-session", cmd)
                self.assertFalse(self.invoke(rt, events, sid="other").ok)
                self.assertEqual(self.sessions, [])

    def test_aider_preserves_json_answer(self):
        answer = '{"answer": 42}'
        result = self.invoke("aider", [answer])
        self.assertTrue(result.ok)
        self.assertEqual(result.output, answer)
        self.assertEqual(self.sessions, [])

    def test_failed_streams_never_count_as_success(self):
        for rt, events in [
            ("dsh", [{"type": "text", "text": "partial"}]),
            ("gemini", [{"type": "message", "role": "assistant", "content": "partial"}]),
            ("opencode", ["startup noise", {"type": "reasoning", "part": {"text": "hidden"}}]),
            ("aider", []),
        ]:
            self.assertFalse(self.invoke(rt, events).ok)
            self.assertIn("exit 7", self.invoke(rt, events, code=7).output)
        for rt, event in [
            ("dsh", {"type": "error", "message": "denied"}),
            ("gemini", {"type": "result", "status": "error", "error": {"message": "denied"}}),
            ("opencode", {"type": "error", "error": {"data": {"message": "denied"}}}),
            ("aider", "litellm.AuthenticationError: denied"),
        ]:
            result = self.invoke(rt, [event])
            self.assertFalse(result.ok)
            self.assertIn("denied", result.output)

    def test_pi_terminal_error_wins_over_prior_message_and_is_redacted(self):
        done = {"type": "message_end", "message": {"role": "assistant", "content": "working"}}
        failure = {"type": "message_end", "message": {
            "role": "assistant", "content": [], "stopReason": "error",
            "errorMessage": '401: {"message":"Token is invalid.","token":"PRIVATE"}'}}
        result = self.invoke("pi", [done, failure, {"type": "agent_end"}])
        self.assertFalse(result.ok)
        self.assertIn("认证失败（401）", result.output)
        self.assertNotIn("PRIVATE", result.output + "".join(self.deltas))
        retry = self.invoke("pi", [failure, {"type": "auto_retry_start"}, done])
        self.assertTrue(retry.ok)
        self.assertEqual(retry.output, "working")

    def test_no_answer_is_distinct_from_model_failure(self):
        for rt, events in [
            ("pi", [{"type": "agent_end"}]),
            ("opencode", [{"type": "step_finish"}]),
            ("dsh", [{"type": "final", "text": "  "}]),
        ]:
            result = self.invoke(rt, events)
            self.assertFalse(result.ok)
            self.assertIn("没有返回正文", result.output)

    def test_structured_failures_are_not_replies(self):
        for rt, events, expected in [
            ("codex", [{"type": "turn.failed", "error": {"message": "model_not_found PRIVATE"}}], "模型不可用"),
            ("claude", [{"type": "assistant", "error": "authentication_failed",
                         "message": {"content": [{"type": "text", "text": "PRIVATE"}]}},
                        {"type": "result", "is_error": True, "result": "401 PRIVATE"}], "认证失败"),
            ("opencode", [{"type": "error", "error": {"data": {"message": "429 PRIVATE"}}}], "请求受限"),
            ("pi", [{"type": "message_end", "message": {"role": "assistant", "stopReason": "error",
                                                        "errorMessage": "unknown PRIVATE"}}], "执行失败"),
        ]:
            with self.subTest(runtime=rt):
                result = self.invoke(rt, events, code=1)
                self.assertFalse(result.ok)
                self.assertIn(expected, result.output)
                self.assertNotIn("PRIVATE", result.output + "".join(self.deltas))

    def test_codex_reconnect_then_success(self):
        result = self.invoke("codex", [{"type": "error", "message": "reconnecting"},
                                       {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
                                       {"type": "turn.completed"}])
        self.assertTrue(result.ok)
        self.assertEqual(result.output, "done")

    def test_gemini_auth_prompt_on_stderr(self):
        self.cli.write_text("#!/bin/sh\necho 'Opening authentication page in your browser. [Y/n]:' >&2\n")
        self.cli.chmod(0o700)
        result = self.adapter.run("test", "sid", str(self.root), runtime="gemini")
        self.assertFalse(result.ok)
        self.assertIn("需要登录", result.output)

    def test_opencode_user_bin_without_shell_path(self):
        binary = self.root / ".opencode/bin/opencode"
        binary.parent.mkdir(parents=True)
        binary.touch(mode=0o700)
        with patch.dict("os.environ", HOME=str(self.root)), patch("shutil.which", return_value=None), \
             patch("os.path.isfile", side_effect=lambda path: path == str(binary)):
            self.assertEqual(adapters._find_binary("opencode"), str(binary))

    def test_broken_homebrew_codex_is_detected_before_execution(self):
        self.cli.touch(mode=0o700)
        adapters._codex_starts.cache_clear()
        self.addCleanup(adapters._codex_starts.cache_clear)
        system = "/opt/homebrew/bin/codex"
        with patch.object(adapters, "_CODEX_BUNDLE", str(self.cli)), \
             patch("shutil.which", return_value=system) as which, patch("subprocess.run") as run:
            run.return_value.returncode = 1
            self.assertEqual(adapters._find_binary("codex"), str(self.cli))
            self.assertEqual(run.call_args.args[0], [system, "--version"])
            adapters._codex_starts.cache_clear()
            run.return_value.returncode = 0
            self.assertEqual(adapters._find_binary("codex"), system)
            which.return_value = "/custom/codex"
            self.assertEqual(adapters._find_binary("codex"), "/custom/codex")
            self.assertEqual(run.call_count, 2)

    def test_gemini_login_on_stdout(self):
        result = self.invoke("gemini", ["Opening authentication page in your browser. [Y/n]:"])
        self.assertFalse(result.ok)
        self.assertIn("需要登录", result.output)
        self.assertFalse(self.deltas)

    def test_aider_only_delivers_answer(self):
        banner = ["HTTPSConnectionPool: metadata unavailable", "PRIVATE",
                  "Detected dumb terminal, disabling fancy input and pretty output.",
                  "Aider v0.86.2", "Model: example", "Git repo: none", "Repo-map: disabled"]
        result = self.invoke("aider", banner + ["--------------", "► **THINKING**", "PRIVATE",
                                               "------------", "► **ANSWER**", "OK", "Tokens: 123 sent, 5 received."])
        self.assertTrue(result.ok)
        self.assertEqual(result.output, "OK")
        self.assertEqual(self.deltas, ["OK"])
        self.assertFalse(self.invoke("aider", banner).ok)

    def test_aider_refuses_interactive_prompts(self):
        self.cli.write_text('#!/bin/sh\nread answer\n'
                            'echo "$answer $AIDER_SHOW_RELEASE_NOTES $AIDER_YES_ALWAYS"\n')
        self.cli.chmod(0o700)
        result = self.adapter.run("test", "sid", str(self.root), runtime="aider")
        self.assertEqual(result.output, "n false false")
