"""Exercise the real send endpoint and reload from a disposable event store."""
import json
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import server
from state_store import StateStore


class PortraitServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "events.sqlite3"
        self.profile = self.path.with_name("portrait.json")
        local = patch("portrait_service.LOCAL_PORTRAIT", self.profile)
        local.start()
        self.addCleanup(local.stop)
        self.store = StateStore(self.path)
        self.addCleanup(lambda: self.store.close())
        sandbox = patch.multiple(
            server, _events=[], _event_seq=0, _state_store=self.store,
            _prompt_token=b"test", _input_q=queue.Queue(), _hermes_memory=Mock(),
        )
        sandbox.start()
        self.addCleanup(sandbox.stop)
        http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True).start()
        self.api = "http://127.0.0.1:%s/api/" % http.server_port

    def request(self, path="memory/portrait", data=None, token="test"):
        body = None if data is None else json.dumps(data).encode()
        req = Request(self.api + path, data=body, headers={"X-FA-Prompt-Token": token})
        with urlopen(req, timeout=3) as response:
            return json.load(response)

    def test_capture_reload_and_lookup(self):
        server.append_event("user", "我喜欢摄影")  # pre-skill
        self.request("send", {"text": "我用 Python 开发 Final Agent"})
        server.append_event("delivery", json.dumps({"text": "完成", "task_id": "a"}))
        self.request("stream/clear", {})
        self.request("send", {"text": "我喜欢摄影"})
        server.append_event("user", "我喜欢散步", request_id="req-local_inbox-auto")
        server.append_event("router", "我喜欢旅行")
        graph = self.request()
        self.assertTrue(graph["skill"])
        self.assertEqual(set(graph["sources"]), {"1", "2", "5"})
        self.assertEqual(len(graph["edges"]), 3)
        self.assertEqual(next(n for n in graph["nodes"] if n["label"] == "摄影")["sources"], [5, 1])
        self.assertNotIn("我用 Python 开发", json.dumps(graph, ensure_ascii=False))
        self.assertEqual(server._input_q.get_nowait()["text"], "我用 Python 开发 Final Agent")
        self.store.close()
        server._state_store = self.store = StateStore(self.path)
        server._events = self.store.load_events()
        self.assertNotIn("portrait_traits", server._events[0])
        self.assertEqual(len(server._events[1]["portrait_traits"]), 2)
        self.assertEqual(self.request(), graph)
        old = self.request("memory/portrait/source?seq=1")
        self.assertEqual([m["seq"] for m in old["messages"]], [1, 2, 3])
        self.assertEqual(old["messages"][-1]["text"], "完成")
        new = self.request("memory/portrait/source?seq=5")
        self.assertEqual(new["messages"][0]["seq"], 5)

    def test_private_and_invalid_source(self):
        server.append_event("router", "我喜欢摄影")
        for suffix, code in [("", 401), ("/source?seq=1", 404), ("/source?seq=x", 400)]:
            with self.assertRaises(HTTPError) as raised:
                self.request("memory/portrait" + suffix, token="" if code == 401 else "test")
            self.assertEqual(raised.exception.code, code)

    def test_curator_failure_does_not_block_send(self):
        with patch("portrait_service.extract_traits", side_effect=ValueError):
            self.assertTrue(self.request("send", {"text": "我喜欢摄影"})["ok"])
        self.assertEqual(self.request()["edges"][0]["relation"], "喜欢")

    def test_local_sources_are_distinct_read_only_and_require_desktop(self):
        self.profile.write_text(json.dumps({"name": "测试人", "records": [{
            "title": "兴趣", "text": "旧摘录", "kind": "摘要",
            "traits": [{"source": "me", "relation": "喜欢", "target": "摄影"}]
        }]}), encoding="utf-8")
        with patch.object(server, "_prompt_token", b""):
            self.assertFalse(self.request()["edges"])
        self.request("send", {"text": "我喜欢摄影"})
        graph = self.request()
        self.assertEqual(graph["nodes"][0]["label"], "测试人")
        self.assertEqual(graph["edges"][0]["sources"], [1, -1])
        self.assertEqual(graph["sources"]["-1"]["excerpt"], "旧摘录")
        self.assertEqual(len(self.store.load_events()), 1)
        self.request("send", {"text": "我不再喜欢摄影了"})
        self.assertFalse(self.request()["edges"])
        self.profile.write_text("bad json", encoding="utf-8")
        self.request("send", {"text": "我在学绘画"})
        self.assertEqual(self.request()["edges"][0]["sources"], [3])
