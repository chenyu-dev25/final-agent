"""Image delivery must preserve the selected native session and user turn."""
import base64
from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import adapters
import gemini_chat
import runtime_protocols as protocols


class ImageDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.image = self.root / "样例 图.png"
        self.image.write_bytes(b"\x89PNG\r\n\x1a\nexample")
        self.enterContext(patch.object(adapters, "resolve_runtime_bin", side_effect=lambda rt: "/bin/" + rt))
        self.adapter = adapters.PiAdapter()
        self.addCleanup(self.adapter.shutdown)

    def test_only_structured_attachments_produce_image_arguments(self):
        prompt = f"附件: {self.image}\n不要把这段话当成附件"
        for rt, flag in (("codex", "-i"), ("opencode", "--file"), ("pi", "@")):
            with self.subTest(rt=rt):
                args = (prompt, "task-id", str(self.root))
                plain = self.adapter._command(*args, runtime=rt)
                self.assertNotIn(flag, plain)
                self.assertNotIn("@" + str(self.image), plain)
                command = self.adapter._command(*args, runtime=rt, images=[str(self.image)])
                if rt == "pi":
                    self.assertIn("@" + str(self.image), command)
                else:
                    self.assertEqual(command[command.index(flag) + 1], str(self.image))
                self.assertEqual(command[-1], prompt)

    def test_opencode_preserves_extensionless_cache_bytes_and_cleans_up(self):
        cache = self.root / "无后缀"
        content = self.image.read_bytes()
        cache.write_bytes(content)
        paths = [str(self.image), str(cache), str(cache)]
        with ExitStack() as resources:
            original, staged = adapters._prepare_images("opencode", paths, resources)
            self.assertEqual(original, str(self.image))
            self.assertEqual(Path(staged).suffix, ".png")
            self.assertEqual(Path(staged).read_bytes(), content)
            self.assertEqual(adapters._prepare_images("codex", paths, resources), tuple(paths[:2]))
        self.assertFalse(Path(staged).exists())
        self.assertEqual(cache.read_bytes(), content)

    def test_claude_resumes_with_structured_input(self):
        images = [str(self.image)]
        cmd = self.adapter._command("看图", "task-id", str(self.root), runtime="claude",
                                    native_session="original", images=images)
        argv, data = adapters._image_request("claude", cmd, "看图", images, "original")
        self.assertEqual(argv[argv.index("--resume")+1], "original")
        self.assertEqual(argv[argv.index("--input-format")+1], "stream-json")
        self.assertNotIn("看图", argv)
        text, image = data["message"]["content"]
        self.assertEqual(text["text"], "看图")
        self.assertEqual(base64.b64decode(image["source"]["data"]), self.image.read_bytes())

    def test_acp_requests_keep_identity_and_do_not_let_cli_guess(self):
        images = [str(self.image)]
        for rt in ("dsh", "gemini"):
            cmd = self.adapter._command("看图", "task-id", str(self.root), runtime=rt,
                                        native_session="original", images=images)
            argv, data = adapters._image_request(rt, cmd, "看图", images, "original")
            self.assertEqual(data["session_id"], "original")
            self.assertEqual(data["images"], images)
            self.assertNotIn("看图", argv)
            self.assertIn("--acp" if rt == "gemini" else "acp", data["cmd"])
        for sid in ("latest", "1"):
            with self.assertRaises(ValueError):
                self.adapter._command("看图", "task-id", str(self.root), runtime="gemini",
                                      native_session=sid, images=images)

    def test_opencode_part_session_and_conflict(self):
        sessions, chunks = [], []
        cli = adapters._CLIOutput("opencode", "", sessions.append, chunks.append, lambda: None)
        part = dict(text="回答", sessionID="ses_test", messageID="msg_one")
        cli.feed(json.dumps(dict(type="text", part=part)))
        self.assertEqual(sessions, ["ses_test"])
        cli.feed(json.dumps(dict(type="text", sessionID="ses_test", part=dict(part, sessionID="ses_other"))))
        self.assertFalse(cli.result(0, "", str(self.root)).ok)
        self.assertEqual(chunks, ["回答"])

    def test_gemini_preserves_order_and_never_counts_old_images(self):
        data = base64.b64encode(self.image.read_bytes()).decode()
        image = {"inlineData": {"data": data, "mimeType": "image/png"}}
        turn = dict(role="user", parts=[image, {"text": "看图"}, image])
        body = gemini_chat.request(dict(contents=[turn]), "fixed")
        self.assertEqual(protocols._user_image_count(body), 2)
        a, b, c = body["messages"][0]["content"]
        self.assertEqual(a, c)
        self.assertEqual(a["image_url"]["url"], "data:image/png;base64," + data)
        self.assertEqual(b, dict(type="text", text="看图"))
        body["messages"].append(dict(role="user", content="继续"))
        self.assertEqual(protocols._user_image_count(body), 0)
        image["inlineData"]["data"] = "not-valid!"
        with self.assertRaises(ValueError):
            gemini_chat.request(dict(contents=[turn]), "fixed")

    def test_no_success_when_relay_only_received_text(self):
        adapter = self.adapter
        with patch.object(adapters.runtime_policy, "configure", return_value={"url": "http://127.0.0.1"}), \
             patch.object(protocols, "task_endpoint") as relay, \
             patch.object(adapter, "_run_command", return_value=adapters.PiResult(True, "OK", str(self.root))):
            endpoint = relay.return_value.__enter__.return_value
            endpoint.images_sent = False
            result = adapter.run("看图", "sid", cwd=str(self.root), runtime="codex", images=[str(self.image)])
        self.assertEqual(relay.call_args.kwargs["image_count"], 1)
        self.assertFalse(result.ok)
        self.assertIn("图片", result.output)
