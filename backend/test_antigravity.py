"""End-to-end stdio contract, using an isolated ACP peer rather than a Google login."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import adapters


class AntigravityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.root), GOOGLE_API_KEY="fixture",
                                          ANTHROPIC_API_KEY="fixture", FA_ROUTER_API_KEY="fixture",
                                          GEMINI_API_KEY="fixture", OPENAI_API_KEY="fixture"))
        self.bin = self.root / ".fa/runtimes/antigravity/agy"
        self.bin.parent.mkdir(parents=True)
        (self.root / ".gemini/antigravity-cli").mkdir(parents=True)
        (self.root / ".fa/runtime-policy.json").write_text(json.dumps(
            dict(revision=1, allowed=["antigravity"], profiles=[], defaultRuntime="antigravity")))
        self.bin.write_text("#!" + sys.executable + "\n" + PEER)
        self.bin.chmod(0o700)
        self.adapter = adapters.PiAdapter(timeout=10)
        self.addCleanup(self.adapter.shutdown)

    def test_version_probe_does_not_inherit_provider_keys_or_count_failed_launches(self):
        self.bin.write_text("#!" + sys.executable + "\nimport os, sys\n"
                            "assert not any(k.endswith('_API_KEY') for k in os.environ)\n"
                            "if sys.argv[1:] == ['login', '--status']:\n"
                            "    print('dummy-private-login')\n"
                            "    sys.exit(0 if os.path.isfile(os.path.expanduser('~/signed-in')) else 1)\n"
                            "assert sys.argv[1:] == ['--version']\n"
                            "print('1.5.30')\n")
        self.assertFalse(adapters._probe_one_runtime("antigravity", deep=False)["ready"])
        (self.root / ".gemini/antigravity-cli/cli.log").touch()
        row = adapters._probe_one_runtime("antigravity")
        self.assertFalse(row["ready"])
        self.assertNotIn("dummy-private-login", str(row))
        (self.root / "signed-in").touch()
        self.assertTrue(adapters._probe_one_runtime("antigravity")["ready"])
        self.bin.write_text("#!/bin/sh\necho unavailable >&2\nexit 127\n")
        self.assertFalse(adapters._probe_one_runtime("antigravity")["ready"])

    def test_ide_symlink_is_not_the_agent(self):
        self.assertEqual(adapters.resolve_runtime_bin("antigravity"), str(self.bin))
        self.bin.unlink()
        ide = self.root / "app/bin/antigravity"
        ide.parent.mkdir(parents=True)
        ide.touch(mode=0o700)
        self.bin.symlink_to(ide)
        with patch("adapters.shutil.which", return_value=str(self.bin)), patch(
                "adapters.os.path.isfile", side_effect=lambda p: str(p) == str(self.bin)):
            self.assertIsNone(adapters.resolve_runtime_bin("antigravity"))

    def test_text_image_and_readonly_account(self):
        image = self.root / "截图.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\nfixture")
        sessions, chunks = [], []
        for text, inputs in [("读图", [str(image)]), ("继续", [])]:
            result = self.adapter.run(text, "fa-local", cwd=str(self.root), runtime="antigravity",
                                      native_session=sessions[0] if sessions else "",
                                      on_session=sessions.append, on_delta=chunks.append, images=inputs)
            self.assertTrue(result.ok, result.output)
            self.assertEqual(result.output, "收到")
            self.assertEqual(result.actual_model, "native-high")
        self.assertEqual(sessions, ["c524d144-45b1-4115-97db-42dfa6f594e4"])
        self.assertEqual(chunks, ["收到", "收到"])


PEER = r'''
import json, os, sys
assert sys.argv[1:] == ["acp", "--stdio"]
assert "FA_ROUTER_API_KEY" not in os.environ
assert "FA_TASK_MODEL" not in os.environ
assert not any(k.endswith("_API_KEY") for k in os.environ)
sid = "c524d144-45b1-4115-97db-42dfa6f594e4"
def output(**data):
    print(json.dumps(data), flush=True)
for line in sys.stdin:
    r = json.loads(line)
    m, p = r["method"], r["params"]
    if m == "initialize":
        v = {"agentCapabilities": {"promptCapabilities": {"image": True}, "sessionCapabilities": {"resume": {}}}}
    elif m in ("session/new", "session/resume"):
        resume = m == "session/resume"
        assert p.get("sessionId") == (sid if resume else None)
        v = {"sessionId": sid, "models": {"currentModelId": "native-high"}}
    elif m == "session/prompt":
        assert p["sessionId"] == sid
        assert [c["type"] for c in p["prompt"]] == (["text"] if resume else ["image", "text"])
        assert p["prompt"][-1]["text"] == ("继续" if resume else "读图")
        output(method="session/update", params={"sessionId": sid, "update":
               {"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"收到"}}})
        v = {"stopReason": "end_turn"}
    else:
        raise ValueError(m)
    output(id=r["id"], result=v)
'''
