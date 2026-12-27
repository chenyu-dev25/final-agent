"""Replay app-authorized uploads through the persisted event feed without re-dispatch."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
from queue import Queue
import tempfile
import threading
import unittest
from unittest.mock import patch

import server
from state_store import StateStore


class UserImageHistoryTests(unittest.TestCase):
    def test_restore_uploads_and_retry_identity(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = self.enterContext(closing(StateStore(home / "state.db")))
        self.enterContext(patch.multiple(server, UPLOADS_DIR=home / "uploads", _events=[], _event_seq=0,
                                         _state_store=store, _input_q=Queue(), _prompt_token=b"test", _portrait=None))
        http = self.enterContext(server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler))
        threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(http.shutdown)
        client = self.enterContext(closing(HTTPConnection("127.0.0.1", http.server_port, timeout=3)))

        def call(endpoint, body=None, token="test", status=200):
            client.request("GET" if body is None else "POST", "/api/" + endpoint,
                           json.dumps(body) if body else None,
                           {"X-FA-Prompt-Token": token, "Content-Type": "application/json"})
            result = client.getresponse()
            self.assertEqual(result.status, status)
            return json.load(result)

        uploads = [call("uploads", dict(name="截图.png", dataBase64="iVBORw0KGgo=")) for _ in range(2)]
        images = [u["path"] for u in uploads]
        doc = call("uploads", dict(name="说明 文档.txt", dataBase64="YWJj"))
        send = dict(text="你好", request_id="uploaded", images=images, files=[doc["path"]])
        call("send", send)
        self.assertEqual(server._input_q.get_nowait()["images"], images)
        stored = store.load_events()
        self.assertEqual(stored[0]["image_uploads"], [u["savedName"] for u in uploads])
        self.assertEqual(stored[0]["file_uploads"], [doc["savedName"]])
        self.assertNotIn(str(home), str(stored))
        server._restore_events(stored)
        public, = call("events", token="")["events"]
        self.assertIs(public["has_uploads"], True)
        self.assertNotIn("image_uploads", public)
        self.assertNotIn("file_uploads", public)
        self.assertNotIn("files", public)
        self.assertNotIn("images", public)
        restored, = call("events")["events"]
        self.assertEqual(restored["images"], images)
        self.assertEqual(restored["files"], send["files"])
        self.assertEqual(restored["text"], send["text"])
        self.assertTrue(call("send", send)["duplicate"])
        call("send", dict(send, images=images[::-1]), status=409)
        call("send", dict(send, images=[]), status=409)
        self.assertTrue(server._input_q.empty())
        self.assertEqual(len(store.load_events()), 1)
