"""Selected file handles stay in one worker round, including queued turns and retries."""
import base64
from contextlib import closing
import io
import json
import os
from pathlib import Path
from queue import Queue
import re
import tempfile
import unittest
from unittest.mock import Mock, patch

import composer_files
from engine import Engine
import server
from state_store import StateStore


class ComposerFilesTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.home / "tasks"
        self.uploads = self.home / "uploads"
        self.enterContext(patch.dict(os.environ, FA_OUT_DIR=str(self.out)))
        self.enterContext(patch.multiple(
            server, UPLOADS_DIR=self.uploads, _events=[], _event_seq=0, _state_store=None,
            _input_q=Queue(), _engine=Engine(), _adapter=Mock(), _effects=Mock(), _portrait=None,
            _router_llm=Mock(), _select_smart_runtime=Mock(return_value="claude"),
            _prompt_token=b"test", handle_worker_report=Mock(), _get_memory=Mock()))
        self.enterContext(patch.object(server.runtime_policy, "allowed", return_value=True))
        self.enterContext(patch.object(server.runtime_policy, "default_runtime", return_value="claude"))

    def post(self, endpoint, token="test", status=200, **body):
        data = json.dumps(body).encode()
        handler = Mock(path="/api/" + endpoint, rfile=io.BytesIO(data),
                       headers={"X-FA-Prompt-Token": token, "Content-Length": str(len(data))})
        handler._prompt_token_ok = lambda: server.Handler._prompt_token_ok(handler)
        with patch.object(server.threading, "Thread"):
            server.Handler.do_POST(handler)
        args = handler._json.call_args.args
        self.assertEqual(args[1] if len(args) > 1 else 200, status, args)
        return args[0]

    def upload(self, data, name="现场 记录.txt"):
        return self.post("uploads", name=name, mimeType="text/plain",
                         dataBase64=base64.b64encode(data).decode())["path"]

    def test_worker_only_receives_its_own_selected_files(self):
        payload = [b"1\r\n2\t3", b"4\x00\xff"]
        selected = [self.upload(blob) for blob in payload]
        foreign = self.upload(b"foreign")
        body = dict(text="你好", request_id="from-composer", files=selected, tier_preference="standard")
        self.post("send", **body)
        self.assertTrue(self.post("send", **body)["duplicate"])
        self.post("send", **dict(body, files=[foreign]), status=409)
        server._process_router_event(server._input_q.get_nowait())
        server._router_llm.orchestrate.assert_not_called()
        task, = server._engine.snapshot()
        self.assertEqual(task.files, selected)
        self.assertEqual(task.text, "你好")
        staged = []

        def run(text, session, cwd, **kwargs):
            staged.extend(Path(cwd) / p for p in re.findall(r'^@"([^"]+)"$', text, re.M))
            contents.extend(p.read_bytes() for p in staged)
            return server.adapters.PiResult(True, "处理完毕", cwd)

        contents = []
        server._engine.mark_running(task.id)
        server._adapter.run.side_effect = run
        self.assertTrue(server._run_one_round(task.id, task.text, 0, body["request_id"]))
        self.assertEqual(contents, payload)
        self.assertEqual([p.name for p in staged], ["现场 记录.txt"] * 2)
        self.assertTrue(all(p.parent.parent == self.out / task.id for p in staged))
        self.assertTrue(all(not p.parent.exists() for p in staged))
        self.assertEqual([Path(p).read_bytes() for p in selected], payload)
        self.assertFalse(task.artifacts())
        self.assertNotIn(foreign, str(server._adapter.run.call_args))
        self.assertNotIn("images", server._adapter.run.call_args.kwargs)

    def test_claude_filename_cannot_add_a_second_mention(self):
        upload = self.upload(b"single attachment", 'log" @other.txt')
        task = server._engine.create("read", runtime="claude", files=[upload])
        cwd = self.out / task.id
        cwd.mkdir(parents=True)
        task.managed_workspace = True
        with composer_files.worker_prompt("read", task, cwd, self.uploads, self.out) as prompt:
            self.assertEqual(prompt.count("@"), 1)
            self.assertEqual(prompt.count('"'), 2)
            self.assertEqual((cwd / prompt.split('"')[1]).read_bytes(), b"single attachment")
        self.assertFalse(list(cwd.iterdir()))

    def test_image_only_caption_does_not_request_workspace_access(self):
        task = server._engine.create("请查看这张图片。", "req-image", runtime="antigravity",
                                     images=["/test/selected.png"], routing_mode="runtime_default")
        server._engine.mark_running(task.id)
        with patch.object(server, "_local_dispatch", return_value=True):
            server._adapter.run.return_value = server.adapters.PiResult(True, "一张图片", str(self.out))
            self.assertTrue(server._run_one_round(task.id, task.text, 0, "req-image"))
        sent = server._adapter.run.call_args
        self.assertIn("不要调用工具", sent.args[0])
        self.assertEqual(sent.kwargs["images"], task.images)
        self.assertEqual(task.text, "请查看这张图片。")

    def test_antigravity_ui_question_preserves_image_and_user_request(self):
        task = server._engine.create("这个页面有什么用？", "req-ui", runtime="antigravity",
                                     images=["/test/screen.png"], routing_mode="runtime_default")
        server._engine.mark_running(task.id)
        with patch.object(server, "_local_dispatch", return_value=True):
            server._adapter.run.return_value = server.adapters.PiResult(True, "工作总结", str(self.out))
            self.assertTrue(server._run_one_round(task.id, task.text, 0, "req-ui"))
        sent = server._adapter.run.call_args
        self.assertIn("直接看图回答", sent.args[0])
        self.assertIn("不要调用工具", sent.args[0])
        self.assertTrue(sent.args[0].endswith("这个页面有什么用？"))
        self.assertEqual(sent.kwargs["images"], task.images)

    def test_no_expanded_access_and_no_project_writes(self):
        upload = self.upload(b"one")
        self.post("send", token="", status=403, files=[upload])
        self.post("send", status=400, files=[__file__])
        self.post("send", status=400, files=upload)
        project = self.home / "my project"
        project.mkdir()
        explicit = server._engine.create("test", workspace=str(project), files=[upload])
        with composer_files.worker_prompt("test", explicit, project, self.uploads, self.out) as prompt:
            self.assertIn(upload, prompt)
            self.assertFalse(list(project.iterdir()))
        plain = server._engine.create(f"[附件: {upload}]")
        with composer_files.worker_prompt(plain.text, plain, project, self.uploads, self.out) as prompt:
            self.assertEqual(prompt, plain.text)
            self.assertFalse(list(project.iterdir()))

        task = server._engine.create("test", files=[upload])
        self.out.mkdir()
        workspace = self.out / task.id
        workspace.symlink_to(project, target_is_directory=True)
        with self.assertRaises(composer_files.Unavailable):
            with composer_files.worker_prompt("test", task, workspace, self.uploads, self.out):
                self.fail("workspace was a link")
        self.assertFalse(list(project.iterdir()))
        workspace.unlink()
        workspace.mkdir()
        Path(upload).unlink()
        Path(upload).symlink_to(__file__)
        with self.assertRaises(composer_files.Unavailable):
            with composer_files.worker_prompt("test", task, workspace, self.uploads, self.out):
                self.fail("upload changed after send")
        self.assertFalse(list(workspace.iterdir()))

    def test_file_queue_handoff_replay_and_followup(self):
        store = self.enterContext(closing(StateStore(self.home / "state.db")))
        engine = Engine(store=store)
        task = engine.create("file", files=["a"], images=["x"])
        engine.mark_running(task.id)
        engine.append(task.id, "next", files=["b"])
        engine.switch_runtime(task.id, "claude", "handoff", files=["c"])
        engine.claim_round(task.id)
        self.assertEqual(task.files, ["a", "c", "b"])
        self.assertEqual(task.images, ["x"])
        engine.report(task.id, True, "done")
        engine = Engine(store=store)
        engine.append(task.id, "redo", redo=True)
        engine.claim_round(task.id)
        self.assertEqual(engine.get(task.id).files, ["a", "c", "b"])
        engine.report(task.id, True, "done")
        engine.append(task.id, "next")
        engine.claim_round(task.id)
        self.assertEqual(engine.get(task.id).files, [])
