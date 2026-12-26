"""Isolated portrait review API. No real event store, profile or executor."""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import server


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.profile = Path(tmp.name) / "portrait.json"
        self.path = self.profile.with_name("portrait-reviews.json")
        local = patch("portrait_service.LOCAL_PORTRAIT", self.profile)
        local.start()
        self.addCleanup(local.stop)
        sandbox = patch.multiple(server, _events=[], _event_seq=0, _state_store=None, _prompt_token=b"fixture")
        sandbox.start()
        self.addCleanup(sandbox.stop)
        http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        threading.Thread(target=http.serve_forever, args=(.02,), daemon=True).start()
        self.url = "http://127.0.0.1:%s/api/memory/portrait" % http.server_port

    def request(self, data=None, token="fixture"):
        url = self.url + ("/review" if data is not None else "")
        body = None if data is None else json.dumps(data).encode()
        req = Request(url, data=body, headers={"X-FA-Prompt-Token": token})
        with urlopen(req, timeout=3) as response:
            return json.load(response)

    def rejected(self, code, *args, **kwargs):
        with self.assertRaises(HTTPError) as error:
            self.request(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def test_classify_confirm_and_remove_without_touching_history(self):
        server.append_event("user", "我喜欢摄影")
        edge = self.request()["edges"][0]
        self.assertTrue(self.request(dict(edge, action="classify", facet="goals"))["ok"])
        self.assertTrue(self.request(dict(edge, action="confirm"))["ok"])
        graph = self.request()
        self.assertEqual(next(f["edges"] for f in graph["facets"] if f["id"] == "goals"), [0])
        self.assertEqual(graph["edges"][0]["basis"], "explicit")
        self.assertTrue(graph["edges"][0]["confirmed"])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("摄影", str(json.loads(self.path.read_text())))
        self.request(dict(edge, action="remove"))
        self.assertFalse(self.request()["edges"])
        self.assertEqual([e["text"] for e in server._events], ["我喜欢摄影"])
        server.append_event("user", "我喜欢摄影")
        graph = self.request()
        self.assertEqual(graph["edges"][0]["sources"], [2])
        self.assertNotIn("1", graph["sources"])
        self.assertFalse(graph["edges"][0].get("confirmed"))

    def test_disconnect_prunes_branch_and_imports(self):
        data = json.dumps({"records": [{
            "title": "摘录", "text": "模拟摘录", "kind": "导入",
            "traits": [{"source": "me", "relation": "喜欢", "target": "摄影"}],
        }]})
        self.profile.write_text(data)
        server.append_event("user", "记住关系：摄影 → 常用 → 胶片相机")
        server.append_event("user", "我喜欢阅读")
        graph = self.request()
        self.assertEqual(len(graph["edges"]), 3)
        edge = next(e for e in graph["edges"] if -1 in e["sources"])
        self.request(dict(edge, action="remove"))
        graph = self.request()
        self.assertEqual({n["label"] for n in graph["nodes"]}, {"我", "阅读"})
        self.assertEqual(set(graph["sources"]), {"2"})
        self.assertEqual(graph["nodes"][0]["sources"], [2])
        self.assertEqual(self.profile.read_text(), data)

    def test_remove_one_branch_preserves_other_evidence(self):
        server.append_event("user", "我喜欢摄影")
        server.append_event("user", "我的同事小林喜欢摄影")
        graph = self.request()
        edge = next(e for e in graph["edges"] if e["source"] != "me")
        self.rejected(400, dict(edge, action="classify", facet="interests"))
        self.request(dict(edge, action="remove"))
        graph = self.request()
        self.assertEqual(len(graph["edges"]), 2)
        photo = next(n for n in graph["nodes"] if n["label"] == "摄影")
        self.assertEqual(photo["sources"], [1])
        self.assertEqual(set(graph["sources"]), {"1", "2"})

    def test_rejects_bad_request_and_missing_token(self):
        server.append_event("user", "我喜欢摄影")
        edge = self.request()["edges"][0]
        body = dict(edge, action="remove")
        self.rejected(401, body, token="")
        with patch.object(server, "_prompt_token", b""):
            self.rejected(401, body)
        for invalid in ([], {}, dict(body, action="other"), dict(body, target="bogus"),
                        dict(body, action="classify", facet="other")):
            self.rejected(400, invalid)
        self.assertFalse(self.path.exists())
        self.path.write_text("corrupt")
        self.rejected(503)
        self.rejected(503, body)
        self.assertEqual(self.path.read_text(), "corrupt")
        self.path.unlink()
        self.profile.write_text("{}")
        self.path.symlink_to(self.profile)
        self.rejected(503, body)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(self.profile.read_text(), "{}")


if __name__ == "__main__":
    unittest.main()
