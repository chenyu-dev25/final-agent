"""ACP transport contract with deterministic, isolated stdio peers."""
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import acp_worker as acp


def reply(i, **result):
    return dict(id=i, result=result)


def notice(event, sid="test-sid", **fields):
    return dict(method="session/update", params=dict(
        sessionId=sid, update=dict(sessionUpdate=event, **fields)))


def message(text, sid="test-sid", kind="agent_message_chunk"):
    return notice(kind, sid, content=dict(type="text", text=text))


class ACPImages(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.images = [root / "图片 1.png", root / "2"]
        # The protocol must preserve bytes even when there is no file extension.
        self.images[0].write_bytes(b"\x89PNG\r\n\x1a\nfixture")
        self.images[1].write_bytes(b"GIF89aSecond")
        self.caps = dict(promptCapabilities=dict(image=True), loadSession=True)
        self.task = dict(session_id="test-sid", text="请比较两张图", images=list(map(str, self.images)))
        self.sent = io.BytesIO()
        self.events = []
        self.enterContext(patch.object(acp, "emit", lambda kind, **fields: self.events.append(dict(type=kind, **fields))))

    def run_turn(self, *frames, runtime="dsh"):
        frames = [reply(1, agentCapabilities=self.caps), *frames]
        raw = b"".join((json.dumps(frame) + "\n").encode() for frame in frames)
        proc = SimpleNamespace(stdin=self.sent, stdout=io.BytesIO(raw))
        acp.Turn(runtime, proc).run(self.task)

    def calls(self):
        return list(map(json.loads, self.sent.getvalue().splitlines()))

    def test_new_turn_preserves_both_images_and_filters_private_payloads(self):
        self.task["session_id"] = ""
        self.run_turn(reply(2, sessionId="test-sid"), message("其他会话", sid="other"),
                      message("不可见内容", kind="agent_thought_chunk"), message("准备"),
                      notice("tool_call", toolCallId="tool1", kind="read", rawInput="hidden"),
                      notice("tool_call_update", toolCallId="tool1", status="completed", rawOutput="hidden"),
                      message("图一"), message("与图二"), reply(3, stopReason="end_turn"))
        sent = self.calls()
        self.assertEqual([f["method"] for f in sent], ["initialize", "session/new", "session/prompt"])
        param = sent[-1]["params"]
        self.assertEqual(param["sessionId"], "test-sid")
        a, b, text = param["prompt"]
        self.assertEqual([a["mimeType"], b["mimeType"]], ["image/png", "image/gif"])
        self.assertEqual([base64.b64decode(x["data"]) for x in (a, b)], [p.read_bytes() for p in self.images])
        self.assertEqual(text, dict(type="text", text=self.task["text"]))
        self.assertEqual(self.events[-1], dict(type="final", text="图一与图二"))
        self.assertEqual([e["type"] for e in self.events],
                         ["session", "text", "tool_call", "tool_result", "text", "text", "final"])
        self.assertNotIn("hidden", str(self.events))

    def test_dsh_prefers_resume(self):
        self.caps["sessionCapabilities"] = dict(resume={})
        self.run_turn(reply(2), message("答复"), reply(3, stopReason="end_turn"))
        self.assertEqual(self.calls()[1]["method"], "session/resume")
        self.assertEqual(self.events[0], dict(type="session", sessionId="test-sid"))

    def test_gemini_load_ignores_replay(self):
        self.run_turn(message("旧回答"), reply(2), message("新回答"), reply(3, stopReason="end_turn"),
                      runtime="gemini")
        self.assertEqual(self.calls()[1]["method"], "session/load")
        self.assertEqual(self.events, [dict(type="init", session_id="test-sid"),
                                      dict(type="message", role="assistant", content="新回答"),
                                      dict(type="result", status="success")])

    def test_failed_resume_never_starts_over(self):
        with self.assertRaisesRegex(acp.Failure, "FA_ACP_SESSION"):
            self.run_turn(dict(id=2, error={"message": "secret"}))
        self.assertEqual([c["method"] for c in self.calls()], ["initialize", "session/load"])

    def test_mismatched_id_rejected_before_sending(self):
        with self.assertRaisesRegex(acp.Failure, "FA_ACP_SESSION"):
            self.run_turn(reply(2, sessionId="another"))
        self.assertEqual(len(self.calls()), 2)

    def test_missing_image_support_never_degrades_to_text(self):
        self.caps["promptCapabilities"]["image"] = False
        with self.assertRaisesRegex(acp.Failure, "FA_ACP_IMAGE"):
            self.run_turn()
        self.assertEqual(len(self.calls()), 1)

    def test_bad_attachment_rejected_before_dispatch(self):
        self.images[1].write_bytes(b"plain text")
        with self.assertRaisesRegex(acp.Failure, "FA_ACP_IMAGE"):
            self.run_turn()
        self.assertEqual(len(self.calls()), 1)

    def test_permission_prompt_cancels(self):
        question = dict(id=4, method="session/request_permission", params=dict(options=[{"optionId": "allow"}]))
        with self.assertRaisesRegex(acp.Failure, "FA_ACP_PERMISSION"):
            self.run_turn(reply(2), question, message("OK"), reply(3, stopReason="end_turn"))
        self.assertEqual(self.calls()[-1]["result"]["outcome"], {"outcome": "cancelled"})
        self.assertNotIn("OK", str(self.events))

    def test_read_image_failure_is_not_success(self):
        with self.assertRaisesRegex(acp.Failure, "FA_ACP_IMAGE"):
            self.run_turn(reply(2), notice("tool_call", toolCallId="1", title="read_image"),
                          notice("tool_call_update", toolCallId="1", status="failed"),
                          message("OK"), reply(3, stopReason="end_turn"))
        self.assertNotIn("OK", str(self.events))

    def test_cancellation_is_not_a_final_reply(self):
        with self.assertRaisesRegex(acp.Failure, "FA_ACP_FAILURE"):
            self.run_turn(reply(2), message("部分回答"), reply(3, stopReason="cancelled"))
        self.assertNotIn("final", str(self.events))

    def test_failure_never_exposes_prompt_or_auth(self):
        with self.assertRaisesRegex(acp.Failure, "^401$"):
            self.run_turn(reply(2), dict(id=3, error={"message": "401 private request body"}))
        self.assertNotIn("private", str(self.events))

    def test_antigravity_image_session_and_native_model(self):
        self.task["session_id"] = ""
        sid = "54238b7c-8d63-488c-88e6-fab02e207346"
        self.run_turn(reply(2, sessionId=sid, models={"currentModelId": "gemini-4-neon-high"}),
                      message("private", sid, kind="agent_thought_chunk"),
                      message("可见结果", sid), reply(3, stopReason="end_turn"), runtime="antigravity")
        self.assertEqual(self.events, [dict(type="session", sessionId=sid, model="gemini-4-neon-high"),
                                       dict(type="text", text="可见结果"), dict(type="final", text="可见结果")])
        prompt = self.calls()[-1]["params"]
        self.assertEqual(prompt["sessionId"], sid)
        self.assertEqual([block["type"] for block in prompt["prompt"]], ["image", "image", "text"])
        self.assertEqual([base64.b64decode(b["data"]) for b in prompt["prompt"][:2]],
                         [f.read_bytes() for f in self.images])

    def test_antigravity_followup_resumes_only_the_exact_conversation(self):
        sid = "54238b7c-8d63-488c-88e6-fab02e207346"
        self.task.update(session_id=sid, images=[], text="继续")
        self.caps["sessionCapabilities"] = {"resume": {}}
        self.run_turn(reply(2, sessionId=sid), message("继续成功", sid),
                      reply(3, stopReason="end_turn"), runtime="antigravity")
        self.assertEqual(self.calls()[1]["method"], "session/resume")
        self.assertEqual(self.calls()[1]["params"]["sessionId"], sid)
        self.assertEqual(self.calls()[2]["params"]["prompt"], [{"type": "text", "text": "继续"}])
        self.assertEqual(self.events[0]["model"], "")

    def test_antigravity_rejects_uuid_prefix_before_resume(self):
        self.task["session_id"] = "54238b7c"
        with self.assertRaisesRegex(acp.Failure, "FA_ACP_SESSION"):
            self.run_turn(runtime="antigravity")
        self.assertEqual(len(self.calls()), 1)

    def test_antigravity_login_is_not_a_success_or_interactive_retry(self):
        self.task["session_id"] = ""
        with self.assertRaisesRegex(acp.Failure, "^FA_ACP_LOGIN$"):
            self.run_turn(dict(id=2, error={"code": -32000, "message": "authentication required; private"}),
                          runtime="antigravity")
        self.assertEqual(self.events, [])
        self.assertEqual(len(self.calls()), 2)
