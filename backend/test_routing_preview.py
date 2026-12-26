"""Deterministic checks. Never open a real user index or call an external service."""
import http.client
from http.server import ThreadingHTTPServer
import io
import json
import threading
import time
import unittest
from unittest.mock import patch

import routing_preview as rp
from router_llm import RouterLLM
import server

QUESTION = "继续修上次首页推荐位的重复展示问题"
ANSWER = dict(decision="TASK", topics=["推荐位"], intent="CONTINUE", reason="要求继续修复。")
ITEM = dict(agent="codex", session_id="fixture-1", title="首页推荐位", snippet="LOCAL_ONLY", updated_at=42)
HITS = dict(engine="memex", candidates=[ITEM])
MODEL = dict(tier="standard", model="demo", source="fixed")


class PreviewTests(unittest.TestCase):
    def setUp(self):
        mock = patch.object(rp, "_lookup", return_value=HITS)
        self.lookup = mock.start()
        self.addCleanup(mock.stop)
        mock = patch.object(rp, "_tier", return_value=MODEL)
        self.tier = mock.start()
        self.addCleanup(mock.stop)
        self.router = RouterLLM(chat_fn=lambda *args: json.dumps(ANSWER))

    def run_preview(self, llm=None, **kw):
        return rp.preview(dict(text=QUESTION), llm or self.router, **kw)

    def test_parallel_and_private(self):
        barrier = threading.Barrier(3, timeout=1)
        calls = []
        def classify(system, text):
            barrier.wait()
            calls.append((system, text))
            return json.dumps(ANSWER)
        self.lookup.side_effect = lambda text: (barrier.wait(), HITS)[1]
        self.tier.side_effect = lambda *a: (barrier.wait(), MODEL)[1]
        result = self.run_preview(RouterLLM(chat_fn=classify))
        self.assertEqual(result["recommendation"]["session_id"], "fixture-1")
        self.assertEqual([c[1] for c in calls], [QUESTION])
        self.assertNotIn("LOCAL_ONLY", str(calls))
        self.assertNotIn("fixture-1", str(calls))
        self.assertEqual(result["model"], MODEL)

    def test_ignore_does_not_expose_sessions(self):
        result = self.run_preview(RouterLLM(chat_fn=lambda *a: json.dumps(dict(ANSWER, decision="IGNORE"))))
        self.assertEqual(result["recommendation"]["action"], "IGNORE")
        self.assertEqual(result["sessions"]["candidates"], [])
        self.assertNotIn("fixture-1", str(result))

    def test_unknown_or_invalid_requires_confirmation(self):
        for answer in ("not json", '[]', '{"decision":"SURE"}', json.dumps(dict(ANSWER, topics=["非原文"]))):
            with self.subTest(answer=answer):
                result = self.run_preview(RouterLLM(chat_fn=lambda *a: answer))
                self.assertEqual(result["recommendation"]["action"], "ASK")
        self.assertEqual(self.run_preview(RouterLLM(api_key=""))["task"]["decision"], "UNCLEAR")

    def test_model_cannot_invent_explicit_new_session(self):
        llm = RouterLLM(chat_fn=lambda *a: json.dumps(dict(ANSWER, intent="NEW")))
        result = self.run_preview(llm)
        self.assertEqual(result["recommendation"]["action"], "ASK")
        self.assertEqual(rp.preview(dict(text="请单独开一个新会话，查推荐位"), llm)["recommendation"]["action"], "NEW")

    def test_ambiguous_and_missing_evidence(self):
        doubled = dict(HITS, candidates=[ITEM, dict(ITEM, agent="pi")])
        nohits = dict(HITS, candidates=[])
        self.assertEqual(rp.recommend(ANSWER, doubled, QUESTION)["action"], "ASK")
        self.assertEqual(rp.recommend(ANSWER, doubled, "用 Pi " + QUESTION)["agent"], "pi")
        claude = dict(HITS, candidates=[ITEM, dict(ITEM, agent="claude_code")])
        self.assertEqual(rp.recommend(ANSWER, claude, "让 Claude Code " + QUESTION)["agent"], "claude_code")
        self.assertEqual(rp.recommend(dict(ANSWER, intent="AUTO"), dict(nohits,engine="skipped"), "继续")["action"], "ASK")
        self.assertEqual(rp.recommend(ANSWER, nohits, QUESTION)["action"], "ASK")
        self.assertEqual(rp.recommend(dict(ANSWER, intent="NEW"), HITS, "单独做")["action"], "NEW")
        self.assertEqual(rp.recommend(dict(ANSWER, intent="AUTO"), nohits, "修推荐位")["action"], "NEW")

    def test_timeout_and_failure_do_not_dispatch_or_echo_errors(self):
        self.lookup.side_effect = lambda text: time.sleep(.5)
        self.tier.side_effect = RuntimeError("not-for-user")
        start = time.monotonic()
        result = self.run_preview(timeout=.09)
        self.assertLess(time.monotonic() - start, .4)
        self.assertEqual(result["sessions"]["engine"], "unavailable")
        self.assertEqual(result["model"]["source"], "unavailable")
        self.assertEqual(result["recommendation"]["action"], "ASK")
        self.assertNotIn("not-for-user", str(result))
        self.assertEqual(result["degraded"], {"sessions":"timeout","model":"unavailable"})
        self.assertIsNone(result["timings_ms"]["sessions"])

    def test_model_timeout_keeps_local_results(self):
        llm = RouterLLM(chat_fn=lambda *a: time.sleep(.3))
        result = self.run_preview(llm, timeout=.06)
        self.assertEqual(result["degraded"], {"task":"timeout"})
        self.assertEqual(result["recommendation"]["action"], "ASK")
        self.assertEqual(result["sessions"], HITS)

    def test_invalid_input_before_work(self):
        for data in ([], {}, {"text":True}, {"text":" "}, {"text":"字" * 2001}, {"text":"password=test"},
                     {"text":"test", "history":[]}, {"text":"test", "tierPreference":"invalid"}):
            with self.assertRaises(ValueError):
                rp.preview(data, self.router)
        self.lookup.assert_not_called()
        self.tier.assert_not_called()

    def test_authenticated_http_only(self):
        with patch.object(server, "_prompt_token", b"test-only"), patch.object(server, "_router_llm", self.router), \
             patch.object(server, "handle_line") as dispatch, \
             ThreadingHTTPServer(("127.0.0.1", 0), server.Handler) as httpd:
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                for token, data, code in (("", {"text":QUESTION},403), ("test-only",{},400),
                                         ("test-only",{"text":QUESTION},200)):
                    conn = http.client.HTTPConnection(*httpd.server_address, timeout=3)
                    conn.request("POST", "/api/routing/preview", json.dumps(data),
                                 {"X-FA-Prompt-Token":token, "Content-Type":"application/json"})
                    resp = conn.getresponse()
                    result = json.loads(resp.read())
                    conn.close()
                    self.assertEqual(resp.status, code)
                    self.assertEqual(resp.getheader("Cache-Control"), "no-store")
                    if code == 200:
                        self.assertEqual(result["recommendation"]["action"], "RESUME")
                dispatch.assert_not_called()
                self.lookup.assert_called_once()
            finally:
                httpd.shutdown()
                thread.join(2)


class ProviderTests(unittest.TestCase):
    def test_strict_json_and_thinking_support(self):
        for model, thinking in (("deepseek-ai/DeepSeek-V4-Flash", False),
                                ("moonshotai/Kimi-K2.7-Code", None), ("Qwen/Qwen3-VL-8B-Instruct", None)):
            llm = RouterLLM(base_url="https://api.siliconflow.cn/v1", model=model, api_key="fixture")
            with patch("urllib.request.urlopen", return_value=io.BytesIO(
                    b'{"choices":[{"message":{"content":"{}"}}]}')) as transport:
                self.assertEqual(llm.chat_isolated("json", "test", json_object=True), "{}")
                body = json.loads(transport.call_args.args[0].data)
                self.assertEqual(body["response_format"], {"type":"json_object"})
                self.assertIs(body.get("enable_thinking"), thinking)
                self.assertNotIn("tools", body)


if __name__ == "__main__":
    unittest.main()
