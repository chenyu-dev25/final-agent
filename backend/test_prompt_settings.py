"""Tests for DSH prompt settings wiring: canonical source, composition, versioned
SQLite persistence, RouterLLM per-call prompt sourcing, and the /api/prompts HTTP
routes (token auth + CAS + malformed/large rejection). No network to LLM.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import server
from prompt_settings import (MAIN_ORDER, CasConflict, PromptSettings,
                             compose_main, load_canonical_data)
from router_llm import (DSH_HOST_PROTOCOL, NOTIFY_SYSTEM, ROUTE_SYSTEM,
                        RouterLLM)
from state_store import StateStore

ROUTE_OK = '{"action":"accept","task_id":null,"ack":"收到，马上处理。","chat_reply":null}'
NOTIFY_OK = "这个报错是空指针，已定位到第 42 行。"
INSPECT_OK = "正在跑第 2 轮，还没有结果。"


def temp_store_path() -> Path:
    folder = tempfile.mkdtemp(prefix="fa-prompts-test-")
    return Path(folder) / "state.sqlite3"


class _Recorder:
    """Records every (system, user); returns canned phase output by content."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def chat(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        if "只输出通知文本" in system:
            return NOTIFY_OK
        if "只输出对用户问题的直接回答" in system:
            return INSPECT_OK
        return ROUTE_OK


class CanonicalSourceTests(unittest.TestCase):
    def test_canonical_source_found_and_parses(self):
        data = load_canonical_data()
        for key in ("shared", "orchestrator", "communication", "scope",
                    "delivery", "dispatch", "policy", "environment"):
            self.assertIn(key, data)
        self.assertTrue(all(v for v in data.values() if isinstance(v, str)))

    def test_compose_matches_frontend_main_order(self):
        canonical = load_canonical_data()
        out = compose_main(canonical)
        self.assertTrue(out.startswith(canonical["shared"].strip()))
        for heading in ("## Communication", "## Ticket scope",
                        "## Delivery requirements", "## subscriptions",
                        "## replies", "## dispatch"):
            self.assertIn(heading, out)
        # worker-only / skills must NOT leak into main
        for banned in ("## worker\n", "## work\n", "handoffWorker",
                       "githubSkill", "feishuSkill"):
            self.assertNotIn(banned, out)
        order_keys = ["shared", "orchestrator", "communication", "scope",
                      "delivery", "subscriptions", "replies", "dispatch",
                      "admission", "handoffMain"]
        positions = []
        for key in order_keys:
            needle = canonical[key].strip() if key not in (
                "communication", "scope", "delivery", "subscriptions",
                "replies", "dispatch") else "## " + {
                "communication": "Communication", "scope": "Ticket scope",
                "delivery": "Delivery requirements", "subscriptions": "subscriptions",
                "replies": "replies", "dispatch": "dispatch"}[key]
            positions.append(out.index(needle))
        self.assertEqual(positions, sorted(positions))

    def test_optional_environment_policy_preserved(self):
        canonical = load_canonical_data()
        out = compose_main(canonical)
        self.assertIn(canonical["environment"].strip(), out)
        self.assertIn(canonical["policy"].strip(), out)
        self.assertTrue(out.endswith(canonical["policy"].strip()))

    def test_environment_policy_omitted_when_blank(self):
        values = {k: "x" for k, _ in MAIN_ORDER}
        values["environment"] = ""
        values["policy"] = ""
        out = compose_main(values)
        self.assertNotIn("Execution environment", out)
        self.assertNotIn("## Policy", out)


class PersistenceTests(unittest.TestCase):
    def test_prompt_revision_persisted_across_reopen(self):
        path = temp_store_path()
        with closing(StateStore(path)) as store:
            ps = PromptSettings(store)
            self.assertEqual(ps.get()[0], 0)  # fresh default revision 0
            rev, values = ps.save(0, {"communication": "EDITED\n\n沟通方式"})
            self.assertEqual(rev, 1)
            self.assertEqual(ps.get()[0], 1)
            self.assertIn("EDITED", values["communication"])
        with closing(StateStore(path)) as store2:
            ps2 = PromptSettings(store2)
            rev, values2 = ps2.get()
            self.assertEqual(rev, 1)
            self.assertIn("EDITED", values2["communication"])
            self.assertEqual(ps2.current_main().count("EDITED"), 1)

    def test_cas_conflict_on_stale_edit(self):
        with closing(StateStore(temp_store_path())) as store:
            ps = PromptSettings(store)
            ps.save(0, {"communication": "v1"})
            ps.save(1, {"communication": "v2"})
            with self.assertRaises(CasConflict):
                ps.save(1, {"communication": "stale"})

    def test_rejects_malformed_values(self):
        with closing(StateStore(temp_store_path())) as store:
            ps = PromptSettings(store)
            with self.assertRaises(ValueError):
                ps.save(0, ["not", "a", "dict"])
            with self.assertRaises(ValueError):
                ps.save(0, {"communication": 123})
            with self.assertRaises(ValueError):
                ps.save("nope", {})
            with self.assertRaises(ValueError):
                ps.save(True, {})


class RecorderModelTests(unittest.TestCase):
    @staticmethod
    def _settings(path):
        store = StateStore(path)
        ps = PromptSettings(store)
        return store, ps, lambda: ps.current_main()

    def test_save_new_revision_used_in_all_phases(self):
        path = temp_store_path()
        store, ps, src = self._settings(path)
        rec = _Recorder()
        llm = RouterLLM(chat_fn=rec.chat, prompt_source=src)
        ps.save(0, {"communication": "沟通方式：立即同步进展与结论\n\n新规则行"})
        llm.route("帮我修个 bug", "task-0001[running]")
        llm.inspect_answer("进度如何", "detail...")
        llm.notify("task-0001", True, "原始结果")
        self.assertEqual(len(rec.calls), 3)
        for system, _ in rec.calls:
            self.assertIn("沟通方式：立即同步进展与结论", system)
            self.assertIn("新规则行", system)
            self.assertNotIn("你是 Final Agent 的 Router（编排者）", system)
            self.assertNotIn(ROUTE_SYSTEM, system)
            self.assertNotIn(NOTIFY_SYSTEM, system)
            self.assertIn(DSH_HOST_PROTOCOL, system)
            self.assertIn("does NOT run a native DSH session/tool loop", system)
        self.assertIn("只输出一个 JSON 对象", rec.calls[0][0])
        self.assertIn("只输出对用户问题的直接回答", rec.calls[1][0])
        self.assertIn("只输出通知文本", rec.calls[2][0])
        store.close()

    def test_restart_persistence_reloaded_by_model(self):
        path = temp_store_path()
        store, ps, src = self._settings(path)
        ps.save(0, {"orchestrator": "orchestrator：主动评估、路由、转述。\n新版行"})
        store.close()
        store2, ps2, src2 = self._settings(path)
        self.assertEqual(ps2.get()[0], 1)
        rec = _Recorder()
        llm = RouterLLM(chat_fn=rec.chat, prompt_source=src2)
        llm.route("再做一个", "（没有任务）")
        self.assertIn("orchestrator：主动评估、路由、转述。", rec.calls[0][0])
        self.assertIn("新版行", rec.calls[0][0])
        store2.close()

    def test_front_drafts_cannot_affect_model(self):
        path = temp_store_path()
        store, ps, src = self._settings(path)
        ps.save(0, {"scope": "SCOPE_SAVED"})
        rec = _Recorder()
        llm = RouterLLM(chat_fn=rec.chat, prompt_source=src)
        llm.route("做点事", "（没有任务）")
        self.assertIn("SCOPE_SAVED", rec.calls[0][0])
        self.assertNotIn("UNSAVED_DRAFT", rec.calls[0][0])
        store.close()

    def test_no_provider_keeps_legacy_contracts(self):
        rec = _Recorder()
        llm = RouterLLM(chat_fn=rec.chat)  # no prompt_source
        llm.route("帮我看报错", "")
        self.assertIn("你是 Final Agent 的 Router（编排者）", rec.calls[0][0])
        self.assertIn(ROUTE_SYSTEM, rec.calls[0][0])


class HttpPromptRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._old_token = server._prompt_token
        server._prompt_token = b"tok-secret"

    @classmethod
    def tearDownClass(cls):
        server._prompt_token = cls._old_token

    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._saved_state_store = server._state_store
        self._saved_ps = getattr(server, "_prompt_settings", None)
        self.store = StateStore(Path(self._tmp_dir.name) / "state.sqlite3")
        self.ps = PromptSettings(self.store)
        server._state_store = self.store
        server._prompt_settings = self.ps
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        server._state_store = self._saved_state_store
        server._prompt_settings = self._saved_ps
        self.store.close()
        self._tmp_dir.cleanup()

    def _req(self, method, path, body=None, token=None):
        headers = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["X-FA-Prompt-Token"] = token
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data,
            headers=headers, method=method)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_runtime_scope_requires_token_and_revision(self):
        from unittest.mock import patch
        with patch.dict(os.environ, HOME=self._tmp_dir.name), \
             patch.object(server, "_ready_agents", return_value=["pi"]), \
             patch.object(server, "_loads", return_value={}):
            def post(body, token="tok-secret"):
                return self._req("POST", "/api/runtime-policy", body=body, token=token)
            update = {"save":True, "revision":0, "allowed":["pi"]}
            self.assertEqual(post(update, "wrong")[0], 401)
            self.assertEqual(post(update)[1]["allowed"], ["pi"])
            self.assertEqual(post(update)[0], 409)
            self.assertEqual(self._req("POST", "/api/send",
                                       body={"text":"写报告", "runtime":"codex"})[0], 403)
            self.assertEqual(post({})[1]["allowed"], ["pi"])

    def test_provider_checks_require_token_and_do_not_return_key(self):
        from unittest.mock import patch
        request = dict(probe="check", revision=0, agent="pi", model="org/model",
                       draft=dict(name="mock", url="https://example.org/v1", key="private-key",
                                  models=["org/model"], agents=["pi"]))
        with patch.dict(os.environ, HOME=self._tmp_dir.name), patch("runtime_probe.check",return_value="auth") as run:
            self.assertEqual(self._req("POST","/api/runtime-policy",body=request)[0],401)
            run.assert_not_called()
            status, result = self._req("POST","/api/runtime-policy",body=request,token="tok-secret")
            self.assertEqual((status,result["status"]),(200,"auth"))
            self.assertNotIn("private-key", str(result))
            run.assert_called_once()

    def test_get_requires_valid_token(self):
        self.assertEqual(self._req("GET", "/api/prompts")[0], 401)
        self.assertEqual(self._req("GET", "/api/prompts", token="wrong")[0], 401)
        self.assertEqual(self._req("GET", "/api/prompts", token="tok-secret")[0], 200)

    def test_get_returns_revision_values_main(self):
        status, body = self._req("GET", "/api/prompts", token="tok-secret")
        self.assertEqual(status, 200)
        self.assertEqual(body["revision"], 0)
        self.assertIsInstance(body["values"], dict)
        self.assertIn("shared", body["values"])
        self.assertTrue(body["main"].startswith(body["values"]["shared"].strip()))

    def test_post_cas_then_get(self):
        _, get0 = self._req("GET", "/api/prompts", token="tok-secret")
        rev0 = get0["revision"]
        values0 = dict(get0["values"])
        values0["communication"] = "改动后的沟通方式"
        values0["skills"] = {"testing": "本机自定义技能"}
        status, body = self._req(
            "POST", "/api/prompts", body={"revision": rev0, "values": values0},
            token="tok-secret")
        self.assertEqual(status, 200)
        self.assertEqual(body["revision"], rev0 + 1)
        self.assertIn("改动后的沟通方式", body["main"])
        _, get2 = self._req("GET", "/api/prompts", token="tok-secret")
        self.assertEqual(get2["revision"], rev0 + 1)
        self.assertIn("改动后的沟通方式", get2["values"]["communication"])
        self.assertEqual(get2["values"]["skills"], values0["skills"])

    def test_post_stale_revision_conflict(self):
        st, _ = self._req("POST", "/api/prompts",
                          body={"revision": 0, "values": {"policy": "P1"}},
                          token="tok-secret")
        self.assertEqual(st, 200)
        st2, _ = self._req("POST", "/api/prompts",
                           body={"revision": 0, "values": {"policy": "stale"}},
                           token="tok-secret")
        self.assertEqual(st2, 409)

    def test_post_rejects_malformed(self):
        st, _ = self._req("POST", "/api/prompts",
                          body={"revision": 0, "values": [1, 2]}, token="tok-secret")
        self.assertEqual(st, 400)
        st, _ = self._req("POST", "/api/prompts",
                          body={"revision": 0, "values": {"policy": 5}}, token="tok-secret")
        self.assertEqual(st, 400)
        st, _ = self._req("POST", "/api/prompts",
                          body={"values": {"policy": "x"}}, token="tok-secret")
        self.assertEqual(st, 400)
        self.assertEqual(self._req("POST", "/api/prompts",
                                   body={"revision": 0, "values": {"policy": "x"}})[0], 401)

    def test_post_rejects_large_body(self):
        big = {"revision": 0, "values": {"policy": "x" * (server.MAX_PROMPT_BYTES + 10)}}
        st, body = self._req("POST", "/api/prompts", body=big, token="tok-secret")
        self.assertEqual(st, 413)
        self.assertEqual(body["error"], "payload too large")
        status, after = self._req("GET", "/api/prompts", token="tok-secret")
        self.assertEqual((status, after["revision"]), (200, 0))

    def test_malformed_json_400(self):
        raw = b"{not json"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/prompts", data=raw,
            headers={"Content-Type": "application/json",
                     "X-FA-Prompt-Token": "tok-secret"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 400)

    def test_cors_allows_prompt_token_header(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/prompts", method="OPTIONS")
        with urllib.request.urlopen(req) as resp:
            allowed = resp.headers.get("Access-Control-Allow-Headers") or ""
        self.assertIn("X-FA-Prompt-Token", allowed)


if __name__ == "__main__":
    unittest.main()
