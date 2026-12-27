"""Offline integration tests. Set FA_CHECK_REAL_CLI=1 to use installed CLIs with a loopback API."""
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import adapters
import runtime_policy as policy
import runtime_probe as probe


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"data":[{"id":"org/small"},{"id":"org/large"},{"id":"<bad>"}]}')

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        key = self.headers.get("x-api-key") or self.headers.get("x-goog-api-key")
        auth = self.headers.get("Authorization") or "Bearer " + str(key)
        self.server.calls.append((self.path, auth, data))
        if auth != "Bearer test-secret":
            self.send_error(401)
            return
        self.send_response(200)
        if self.path == "/v1/chat/completions" and not data.get("stream"):
            # The Aider task worker (unlike its probe) uses a non-streaming completion.
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            msg = dict(role="assistant", content="OK")
            self.wfile.write(json.dumps(dict(model=self.server.actual or data["model"], id="chatcmpl-test",
                object="chat.completion", created=1, choices=[dict(index=0, message=msg, finish_reason="stop")])).encode())
            return
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        def send(kind, **fields):
            event = dict(type=kind, **fields)
            self.wfile.write(("event: " + kind + "\ndata: " + json.dumps(event) + "\n\n").encode())
        model = self.server.actual or data.get("model")
        if self.path == "/v1/messages":
            send("message_start", message=dict(id="msg_test", model=model, role="assistant", type="message",
                 content=[], stop_reason=None, usage=dict(input_tokens=4, output_tokens=0)))
            send("content_block_start", index=0, content_block=dict(type="text", text=""))
            send("content_block_delta", index=0, delta=dict(type="text_delta", text="OK"))
            send("content_block_stop", index=0)
            send("message_delta", delta=dict(stop_reason="end_turn", stop_sequence=None), usage=dict(output_tokens=1))
            send("message_stop")
            return
        if self.path == "/v1/responses":
            item = dict(id="msg_test", type="message", role="assistant",
                        content=[dict(type="output_text", text="OK", annotations=[])])
            send("response.created", response=dict(id="resp_test", model=model, output=[]))
            send("response.output_item.added", item=dict(item,content=[]), output_index=0)
            send("response.output_text.delta", delta="OK", item_id="msg_test", output_index=0, content_index=0)
            send("response.output_item.done", item=item, output_index=0)
            send("response.completed", response=dict(id="resp_test", model=model, status="completed",output=[item]))
            return
        if self.path.startswith("/v1/models/"):
            event = dict(modelVersion=model or self.path.split("/models/")[1].split(":stream")[0],
                         candidates=[dict(index=0,content=dict(role="model",parts=[dict(text="OK")]),finishReason="STOP")])
            self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
            return
        reply, reason = {"role": "assistant", "content": "OK"}, "stop"
        if data.get("tools") and getattr(self.server, "read_once", None):
            # Exercise OpenCode's real external_directory prompt on an isolated fixture.
            # OpenCode 1.x calls the argument filePath, 2.x declares it as path.
            read = next(t["function"] for t in data["tools"] if t["function"]["name"] == "read")
            field = "path" if "path" in read["parameters"]["properties"] else "filePath"
            args = json.dumps({field: self.server.read_once})
            self.server.read_once = None
            reply = {"role": "assistant", "tool_calls": [
                dict(index=0, id="call_1", type="function", function=dict(name="read", arguments=args))
            ]}
            reason = "tool_calls"
        for delta, finish in [(reply, None), ({}, reason)]:
            event = dict(model=self.server.actual or data["model"], id="chatcmpl-test", created=1,
                         object="chat.completion.chunk", choices=[dict(index=0, delta=delta, finish_reason=finish)])
            self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


class ProbeTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=home, PI_CODING_AGENT_DIR="", XDG_CONFIG_HOME="",
                                     OPENCODE_CONFIG="", XDG_DATA_HOME=""))
        self.home = Path(home)
        self.agents = ["pi", "opencode"]
        self.models = ["org/small","org/large"]
        self.v = dict(name="Fixture", url="https://example.invalid/v1", key="test-secret",
                      models=self.models, agents=self.agents)
        self.body = dict(allowed=self.agents, revision=0, add=self.v)

    def receipts(self, statuses):
        with patch.object(probe, "check", side_effect=statuses):
            return [policy.probe(dict(revision=0, draft=self.v, probe="check", agent=rt, model=m))
                    for rt in self.agents for m in self.models]

    def test_reject_missing_forged_changed_stale_or_all_failed(self):
        receipts = self.receipts(["ok"] * 4)
        for values in ([], receipts[:3], receipts[:3]+[receipts[0]],
                       receipts[:3]+[dict(receipts[3], proof="fake")], self.receipts(["auth"]*4)):
            with self.assertRaises(policy.InvalidSetting):
                policy.save(dict(self.body,receipts=values),self.agents)
        for edit in ({"key":"changed"}, {"url":"https://other.invalid/v1"}, {"models":["alternative"]}):
            with self.assertRaises(policy.InvalidSetting):
                policy.save(dict(self.body,receipts=receipts, add=dict(self.v, **edit)),self.agents)
        with patch("runtime_policy.time.time",return_value=receipts[0]["time"]+2000):
            with self.assertRaises(policy.InvalidSetting):
                policy.save(dict(self.body,receipts=receipts), self.agents)
        self.assertFalse((self.home/".fa/runtime-policy.json").exists())

    def test_partial_success_fail_closed_after_reload_and_recheck(self):
        receipts = self.receipts(["auth","ok","ok","mismatch"])
        policy.save(dict(self.body,receipts=receipts),self.agents)
        self.assertEqual(policy.select(self.models[0],self.agents,self.agents,{})[0],"")
        self.assertEqual(policy.select(self.models[0],self.agents,self.agents,{},explicit="opencode")[0],"opencode")
        self.assertEqual(policy.select(self.models[0],self.agents,self.agents,{},explicit="pi")[0],"")
        self.assertEqual(policy.select(self.models[1],self.agents,self.agents,{})[0],"pi")
        view = policy.public(policy.read(),self.agents,{},self.agents,{})
        self.assertNotIn("test-secret",json.dumps([view,receipts]))
        self.assertNotIn("proof",json.dumps(view))
        pid = view["profiles"][0]["id"]
        old = policy.binding("opencode",self.models[0])
        with patch.object(probe, "check", return_value="auth"):
            result = policy.probe(dict(revision=1, profile=pid, probe="check",agent="opencode",model=self.models[0]))
        self.assertEqual(result["revision"],2)
        self.assertEqual(policy.select(self.models[0],self.agents,self.agents,{})[0],"")
        with self.assertRaises(policy.InvalidSetting):
            policy.configure("opencode",self.models[0],old,{})
        self.assertTrue(policy.binding("pi", self.models[1]))
        p = policy.read()
        p["profiles"][0]["key"] = "edited"
        self.assertFalse(policy.binding("pi", self.models[1],p))

    def test_old_profiles_and_native_matches_cannot_bypass_check(self):
        v = policy._profile(dict(self.v,agents=["opencode"]))
        p = dict(allowed=self.agents, profiles=[v],revision=1)
        self.assertFalse(policy.binding("opencode",self.models[0],p))
        with patch("model_catalog.native_bindings",return_value=[dict(model=self.models[0],provider="sf",
                                                                     arg="sf/org/small",host="example.org")]):
            self.assertEqual(policy.select(self.models[0],self.agents,self.agents,{},p=p)[0],"")

    def test_update_requires_new_evidence_and_preserves_previous_on_failure(self):
        rows = self.receipts(["ok"] * 4)
        old = policy.save(dict(self.body,receipts=rows),self.agents)["profiles"][0]
        update = dict(self.body, revision=1, remove=old["id"], add=dict(self.v,key="changed"))
        with self.assertRaises(policy.InvalidSetting):
            policy.save(dict(update, receipts=rows),self.agents)
        self.assertEqual(policy.read()["profiles"],[old])
        self.assertTrue(policy.binding("pi",self.models[0]))
        with patch.object(probe,"check",return_value="ok"):
            fresh = [policy.probe(dict(probe="check", draft=update["add"], agent=rt, model=m,revision=1))
                     for rt in self.agents for m in self.models]
        new = policy.save(dict(update,receipts=fresh),self.agents)["profiles"][0]
        self.assertEqual(new["key"], "changed")
        self.assertNotEqual(old["id"],new["id"])

    def test_disabled_unsupported_and_stale(self):
        policy.save(dict(allowed=["pi"],revision=0),self.agents)
        with patch.object(probe,"check") as run:
            for rt in ["opencode","codex"]:
                with self.assertRaises(policy.InvalidSetting):
                    policy.probe(dict(revision=1,draft=self.v,probe="check",agent=rt,model=self.models[0]))
            with self.assertRaises(policy.Conflict):
                policy.probe(dict(revision=0,draft=self.v,probe="check",agent="pi",model=self.models[0]))
            run.assert_not_called()

    def fixture(self):
        api = self.enterContext(ThreadingHTTPServer(("127.0.0.1",0),Fixture))
        api.calls, api.actual = [], None
        threading.Thread(target=api.serve_forever, daemon=True).start()
        self.addCleanup(api.shutdown)
        self.v["url"] = f"http://127.0.0.1:{api.server_port}/v1"
        return api

    def test_catalog_and_stream(self):
        self.fixture()
        with patch.object(adapters,"detect_runtimes",return_value=[
            dict(id="codex",available=True), dict(id="pi",available=False), dict(id="future",available=True)
        ]), patch.object(probe,"check") as check:
            result = policy.probe(dict(probe="models",draft={"url":self.v["url"],"key":self.v["key"]}, revision=0))
            self.assertEqual(result["models"],self.models)
            self.assertEqual([r["status"] for r in result["runtimes"]],["pending","not_installed","unsupported"])
            self.assertNotIn("test-secret", json.dumps(result))
            check.assert_not_called()
        self.assertEqual(probe._receipt(b'data: {"model":"other"}\n',"requested"),"mismatch")
        self.assertEqual(probe._receipt(b'data: {"choices":[]}\n',"requested"),"unconfirmed")
        self.assertEqual(probe._receipt(b'data: {"model":"x","choices":[{"delta":{"tool_calls":[{}]}}]}',"x"),"invalid")

    @unittest.skipUnless(os.environ.get("FA_CHECK_REAL_CLI")=="1","optional installed CLI test")
    def test_real_agents_with_mock_endpoint(self):
        api = self.fixture()
        for rt in self.agents:
            for key, actual, expected in [("test-secret",None,"ok"),("bad",None,"auth"),("test-secret","other","mismatch")]:
                with self.subTest(runtime=rt,expected=expected):
                    api.actual = actual
                    api.calls.clear()
                    v = policy._profile(dict(self.v,key=key))
                    self.assertEqual(probe.check(v,rt,self.models[0]),expected)
                    self.assertEqual(len(api.calls),1)
                    path, auth, payload = api.calls[0]
                    self.assertEqual((path,auth,payload["model"]),("/v1/chat/completions","Bearer "+key,self.models[0]))
                    self.assertEqual(len(payload["messages"]),1)
                    self.assertNotIn("tools",payload)
        self.assertFalse((self.home/".fa").exists())

    @unittest.skipUnless(os.environ.get("FA_CHECK_REAL_CLI")=="1","optional installed CLI test")
    def test_native_agents_with_mock_endpoint(self):
        api = self.fixture()
        model = self.models[0]
        for rt, suffix in [("codex","responses"), ("claude","messages"), ("dsh","messages"),
                           ("gemini","models/org/small:streamGenerateContent?alt=sse"), ("aider","chat/completions")]:
            if not adapters.resolve_runtime_bin(rt):
                continue
            with self.subTest(runtime=rt):
                api.calls.clear()
                v = policy._profile(dict(self.v,agents=[rt]))
                self.assertEqual(probe.check(v,rt,model),"ok", (rt,len(api.calls)))
                self.assertEqual(len(api.calls),1)
                path, auth, payload = api.calls[0]
                self.assertEqual((path,auth),("/v1/"+suffix,"Bearer test-secret"))
                self.assertNotIn("tools",payload)
                self.assertNotIn("system",payload)
                self.assertNotIn(str(self.home),json.dumps(payload))
                self.assertIn("Reply only OK.",json.dumps(payload))

    def test_all_known_agent_protocols_and_receipts(self):
        import runtime_protocols as protocols
        self.assertEqual(set(protocols.PROTOCOLS), set(adapters.AGENT_RUNTIMES) - {"antigravity"})
        with self.assertRaises(policy.InvalidSetting):
            policy._profile(dict(self.v, agents=["antigravity"]))
        for rt in protocols.PROTOCOLS:
            self.assertEqual(policy._profile(dict(self.v,agents=[rt]))["agents"],[rt])
        for protocol, value in [("generate", {"modelVersion":"x"}), ("responses", {"response":{"model":"x"}}),
                                ("messages", {"message":{"model":"x"}})]:
            raw = ("data: "+json.dumps(value)+"\n").encode()
            self.assertEqual(probe._native_receipt(raw,"x",protocol),"ok")
            self.assertEqual(probe._native_receipt(raw,"y",protocol),"mismatch")
            self.assertEqual(probe._native_receipt(b"data: {}","x",protocol),"unconfirmed")
        self.assertEqual(probe._native_receipt(b'data: {"item":{"type":"function_call"}}',"x","responses"),"invalid")
        self.assertEqual(probe._native_receipt(b'data: {"content_block":{"type":"tool_use"}}',"x","messages"),"invalid")

    @unittest.skipUnless(os.environ.get("FA_CHECK_REAL_CLI")=="1","optional installed CLI test")
    def test_real_dispatch_native_endpoints(self):
        api = self.fixture()
        model = self.models[0]
        agents = [rt for rt in ("codex","claude","dsh","gemini","aider") if adapters.resolve_runtime_bin(rt)]
        if not agents:
            self.skipTest("No native clients")
        self.enterContext(patch.dict(os.environ,{k:os.environ[k] for k in ("HOME","TMPDIR","PATH","LANG")
                                               if k in os.environ},clear=True))
        draft = dict(self.v, agents=agents, models=[model])
        rows = [policy.probe(dict(probe="check",draft=draft,agent=rt,model=model,revision=0)) for rt in agents]
        self.assertTrue(all(r["status"] == "ok" for r in rows))
        policy.save(dict(self.body,allowed=agents,add=draft,receipts=rows),agents)
        for rt in agents:
            with self.subTest(runtime=rt):
                api.calls.clear()
                folder = self.home / ("task-"+rt)
                folder.mkdir()
                # Gemini 0.73 requires the owner to trust the workspace before headless execution.
                # Only authorize this freshly created, empty test folder for this process.
                trust = {"GEMINI_CLI_TRUST_WORKSPACE": "true"} if rt == "gemini" else {}
                with patch.dict(os.environ, trust):
                    result = adapters.PiAdapter(timeout=45).run("Reply only OK.", "test", cwd=str(folder),
                           model=model,runtime=rt,expected_binding=policy.binding(rt, model))
                self.assertTrue(result.ok,(rt,len(api.calls),str(result)[:240]))
                self.assertEqual(result.actual_model, model)
                self.assertTrue(api.calls)
                self.assertTrue(all(auth=="Bearer test-secret" and body.get("model",model)==model
                                    for _,auth,body in api.calls))

    @unittest.skipUnless(os.environ.get("FA_CHECK_REAL_CLI") == "1", "optional installed CLI test")
    def test_claude_reads_selected_file_before_first_model_call(self):
        from types import SimpleNamespace
        import composer_files
        if not adapters.resolve_runtime_bin("claude"):
            self.skipTest("Claude Code not installed")
        self.enterContext(patch.dict(os.environ, {k: os.environ[k] for k in ("HOME", "TMPDIR", "PATH", "LANG")
                                                  if k in os.environ}, clear=True))
        api = self.fixture()
        model = self.models[0]
        draft = dict(self.v, agents=["claude"], models=[model])
        receipt = policy.probe(dict(probe="check", draft=draft, agent="claude", model=model, revision=0))
        self.assertEqual(receipt["status"], "ok")
        policy.save(dict(self.body, allowed=["claude"], add=draft, receipts=[receipt]), ["claude"])
        api.calls.clear()
        uploads = self.home / "uploads"
        uploads.mkdir()
        upload = uploads / ("a" * 32 + "-核对 单.txt")
        upload.write_text("only-in-attachment-720913")
        task = SimpleNamespace(id="task-0001", runtime="claude", managed_workspace=True,
                               external=False, files=[str(upload)])
        cwd = self.home / task.id
        cwd.mkdir()
        with composer_files.worker_prompt("Read the attachment", task, cwd, uploads, self.home) as prompt:
            self.assertNotIn("720913", prompt)
            result = adapters.PiAdapter(timeout=45).run(prompt, "file", cwd=str(cwd), model=model,
                        runtime=task.runtime, expected_binding=policy.binding(task.runtime, model))
        self.assertTrue(result.ok, result.output)
        self.assertIn("only-in-attachment-720913", json.dumps(api.calls[0][2]["messages"]))
        self.assertFalse(list(cwd.glob(".fa-input-*")))

    def test_concurrent_dsh_tiers_share_history_not_model_patches(self):
        import runtime_protocols as protocols
        profile = dict(self.v, id="fa-1122334455667788")
        root = protocols.session_root(self.home, "dsh", profile["id"], "org/original")
        base = root / "cordis.patch.yml"
        root.mkdir(parents=True)
        base.write_text("[]")
        paths = []
        first, second = self.models
        a, b = ["dsh", "headless"], ["dsh", "headless"]
        env_a, env_b = {}, {}
        def run(model, env, cmd):
            return protocols.task_endpoint(profile, "dsh", model, env, cmd, self.home, session_model="org/original")
        with run(first, env_a, a), run(second, env_b, b):
            for cmd, env, model in ((a, env_a, first), (b, env_b, second)):
                self.assertEqual(env["DSH_HOME"], str(root))
                path = Path(cmd[cmd.index("--patch") + 1])
                paths.append(path)
                self.assertNotIn(env["DEEPSEEK_API_KEY"], path.read_text())
                self.assertEqual(json.loads(path.read_text())[0]["config"]["model"], model)
            self.assertNotEqual(*paths)
            self.assertEqual(base.read_text(), "[]")
        self.assertFalse(any(p.exists() for p in paths))

    @unittest.skipUnless(os.environ.get("FA_CHECK_REAL_CLI") == "1", "optional installed CLI test")
    def test_opencode_headless_tools_and_permission_prompt(self):
        if not adapters.resolve_runtime_bin("opencode"):
            self.skipTest("requires OpenCode")
        env = {k: os.environ[k] for k in ("HOME", "TMPDIR", "PATH", "LANG") if k in os.environ}
        # Keep this test independent of Claude skill manifests in ancestor folders.
        env.update(OPENCODE_DISABLE_CLAUDE_CODE_SKILLS="1",
                   OPENCODE_DISABLE_DEFAULT_PLUGINS="1", OPENCODE_DISABLE_MODELS_FETCH="1",
                   OPENCODE_DISABLE_AUTOUPDATE="1", OPENCODE_DISABLE_PROJECT_CONFIG="1",
                   BUN_CONFIG_NO_INSTALL="1")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        api = self.fixture()
        policy.save(dict(self.body, receipts=self.receipts(["ok"] * 4)), self.agents)
        folder = self.home / "task"
        folder.mkdir()
        sibling = self.home / "example.txt"
        sibling.write_text("outside task workspace")
        api.read_once = str(sibling.resolve())
        result = adapters.PiAdapter(timeout=20).run("Read the example.", "test", cwd=str(folder),
                                                   model=self.models[0], runtime="opencode")
        tools = {tool["function"]["name"] for _, _, body in api.calls for tool in body.get("tools", [])}
        self.assertIn("read", tools)
        self.assertFalse({"question", "plan_enter", "plan_exit"} & tools)
        self.assertFalse(result.ok)
        self.assertIn("未授权", result.output)
        self.assertNotIn("outside task workspace", json.dumps(api.calls))

    @unittest.skipUnless(os.environ.get("FA_CHECK_REAL_CLI") == "1", "optional installed CLI test")
    def test_native_resume_uses_new_model_and_keeps_history(self):
        self.agents = [rt for rt in ("codex", "dsh") if adapters.resolve_runtime_bin(rt)]
        if not self.agents:
            self.skipTest("requires Codex or DSH")
        self.enterContext(patch.dict(os.environ, {k: os.environ[k] for k in ("HOME","TMPDIR","PATH","LANG")
                                                  if k in os.environ}, clear=True))
        api = self.fixture()
        self.v.update(agents=self.agents)
        policy.save(dict(self.body, allowed=self.agents, receipts=self.receipts(["ok"] * (2 * len(self.agents)))),
                    self.agents)
        adapter = adapters.PiAdapter(timeout=45)
        self.addCleanup(adapter.shutdown)
        first = self.models[0]
        for rt in self.agents:
            with self.subTest(runtime=rt):
                folder = self.home / rt
                folder.mkdir()
                ids = []
                for i, model in enumerate(self.models):
                    api.calls.clear()
                    result = adapter.run("Reply OK." if i else "Remember FA_MARKER_819. Reply OK.",
                                         "test", cwd=str(folder), runtime=rt, model=model,
                                         session_model=first if i else "", native_session=ids[0] if i else "",
                                         expected_binding=policy.binding(rt, model), on_session=ids.append)
                    self.assertTrue(result.ok, result.output[:150])
                    self.assertEqual(len(ids), 1)
                    self.assertEqual(result.actual_model, model)
                    self.assertTrue(any("FA_MARKER_819" in str(body) for _, _, body in api.calls))
                    self.assertTrue(all(body["model"] == model for _, _, body in api.calls))

    @unittest.skipUnless(os.environ.get("FA_CHECK_REAL_CLI") == "1", "optional installed CLI test")
    def test_continue_from_pi_to_dsh_with_loopback_api(self):
        import server
        from unittest.mock import Mock
        from state_store import StateStore
        from engine import Engine

        clients = ["pi", "dsh"]
        if not all(adapters.resolve_runtime_bin(rt) for rt in clients):
            self.skipTest("requires Pi and DSH")
        self.enterContext(patch.dict(os.environ, {k: os.environ[k] for k in ("HOME","TMPDIR","PATH","LANG")
                                                  if k in os.environ}, clear=True))
        api = self.fixture()
        model = self.models[0]
        draft = dict(self.v, agents=clients, models=[model])
        checks = [policy.probe(dict(probe="check", draft=draft, agent=rt, model=model, revision=0))
                  for rt in clients]
        policy.save(dict(allowed=clients, revision=0, add=draft, receipts=checks), clients)
        store = StateStore(self.home / "test.sqlite3")
        self.addCleanup(store.close)
        adapter = adapters.PiAdapter(timeout=45)
        self.addCleanup(adapter.shutdown)
        engine = Engine(store=store)
        effects = Mock()
        self.enterContext(patch.multiple(server, _state_store=store, _engine=engine, _effects=effects,
                                         _active_timers={}, _latest_timing={},
                                         _adapter=adapter, _events=[], _event_seq=0, _live_output={},
                                         _runtime_cooldown={}, _router_llm=None))
        self.enterContext(patch.object(server, "handle_worker_report"))
        folder = self.home / "work"
        task = engine.create("Reply only OK.", "r1", runtime="pi", workspace=str(folder),
                             model=model, dispatch={"binding":policy.binding("pi", model)})
        server.run_task_rounds(task.id)
        self.assertEqual(task.state, "completed")
        policy.save(dict(allowed=["dsh"], revision=1), clients)
        api.calls.clear()
        server.handle_line("继续", "r2", task_hint=task.id)
        self.assertEqual(task.runtime, "dsh")
        server.run_task_rounds(task.id)
        restored, = Engine(store=store).snapshot()
        self.assertEqual((restored.id, restored.state, restored.workspace), (task.id, "completed", str(folder)))
        self.assertEqual([(r["runtime"], r["actual_model"]) for r in restored.round_reports.values()],
                         [("pi", model), ("dsh", model)])
        self.assertEqual(restored.round_request_ids, {0:["r1"], 1:["r2"]})
        self.assertTrue(any(path == "/v1/messages" and "任务交接单" in str(data)
                            for path, _, data in api.calls))

    @unittest.skipUnless(os.environ.get("FA_CHECK_REAL_CLI") == "1", "optional installed CLI test")
    def test_native_to_fa_handoff_uses_verified_loopback_provider(self):
        import server
        from unittest.mock import Mock
        from engine import Engine

        clients = [rt for rt in ("dsh", "codex") if adapters.resolve_runtime_bin(rt)]
        if not clients:
            self.skipTest("requires Codex or DSH")
        self.enterContext(patch.dict(os.environ, {k: os.environ[k] for k in ("HOME", "TMPDIR", "PATH", "LANG")
                                                  if k in os.environ}, clear=True))
        api = self.fixture()
        model = self.models[0]
        draft = dict(self.v, agents=clients, models=[model])
        checks = [policy.probe(dict(probe="check", draft=draft, agent=rt, model=model, revision=0))
                  for rt in clients]
        policy.save(dict(allowed=[*clients, "antigravity"], revision=0, add=draft, receipts=checks),
                    adapters.AGENT_RUNTIMES)
        adapter = adapters.PiAdapter(timeout=45)
        self.addCleanup(adapter.shutdown)
        engine = Engine()
        self.enterContext(patch.multiple(server, _state_store=None, _engine=engine, _effects=Mock(),
                                         _active_timers={}, _latest_timing={},
                                         _adapter=adapter, _events=[], _event_seq=0, _live_output={},
                                         _runtime_cooldown={}, _router_llm=None, handle_worker_report=Mock()))
        for rt in clients:
            with self.subTest(runtime=rt):
                task = engine.create("Reply only OK.", runtime="antigravity", routing_mode="runtime_default",
                                     workspace=str(self.home / rt))
                engine.report(task.id, True, "OK", actual_model="native")
                api.calls.clear()
                server.handle_line("继续", "again", task_hint=task.id, runtime=rt, tier_models={"standard": model})
                self.assertEqual((task.runtime, task.model), (rt, model))
                server.run_task_rounds(task.id)
                self.assertEqual(task.state, "completed")
                self.assertEqual(task.round_reports[1]["actual_model"], model)
                self.assertEqual(task.round_reports[1]["provider_host"], "127.0.0.1")
                self.assertTrue(api.calls)
                self.assertTrue(all(auth == "Bearer test-secret" and body["model"] == model
                                    for _, auth, body in api.calls))

    def test_title_containing_user_prompt_is_not_a_probe(self):
        from types import SimpleNamespace
        agent = SimpleNamespace(rt="opencode",model="org/chat",prompt="Reply only OK.")
        user = dict(role="user",content=json.dumps(agent.prompt))
        title = dict(role="user",content="Generate a title")
        with self.assertRaises(ValueError):
            probe._probe_body(agent,dict(stream=True,model=agent.model,messages=[title,user]))
        payload = probe._probe_body(agent,dict(stream=True,model=agent.model,messages=[user],metadata={"local":"secret"}))
        self.assertNotIn("metadata",payload)
        self.assertEqual(payload["messages"],[dict(role="user",content=agent.prompt)])

    def test_aider_probe_strips_only_known_wrapper(self):
        from types import SimpleNamespace
        agent = SimpleNamespace(rt="aider", model="org/chat", prompt="Reply only OK. Check 123")
        turns = [dict(role="system", content="local context"),
                 dict(role="user", content="I am not sharing the full contents of any files with you yet."),
                 dict(role="assistant", content="Ok."),
                 dict(role="user", content=agent.prompt + "\n\nReply in English.\n")]
        body = dict(stream=True, model=agent.model, messages=turns)
        self.assertEqual(probe._probe_body(agent, body)["messages"], [dict(role="user", content=agent.prompt)])
        for index in (1, 2, 3):
            changed = list(turns)
            changed[index] = dict(turns[index], content=turns[index]["content"] + "extra")
            with self.assertRaises(ValueError):
                probe._probe_body(agent, dict(body, messages=changed))

    def test_discovery_filters_and_paginates_without_following_urls(self):
        pages = [{"models":[{"name":"models/test","supportedGenerationMethods":["generateContent"]},
                            {"name":"models/embed","supportedGenerationMethods":["embedContent"]}],
                  "nextPageToken":"two/three"},
                 {"models":[{"name":"models/test"},{"name":"models/org/other"}]}]
        with patch.object(probe,"_request",side_effect=[("ok",json.dumps(p)) for p in pages]) as req:
            result = probe.models(dict(self.v,url="https://generativelanguage.googleapis.com/v1beta"))
            self.assertEqual(result["models"],["test","embed","org/other"])
            self.assertEqual(result["nonChat"],["embed"])
            self.assertEqual(req.call_args.args[1],"/models?pageToken=two%2Fthree")
            self.assertEqual(req.call_args.kwargs["rt"],"gemini")
        with patch.object(probe,"_request",return_value=("ok",json.dumps(pages[0]))):
            self.assertEqual(probe.models(self.v)["status"],"invalid")

    def test_unavailable_and_disabled_agents_do_not_get_billed(self):
        policy.save(dict(allowed=["pi"],revision=0),adapters.AGENT_RUNTIMES)
        with patch.object(adapters,"detect_runtimes",return_value=[
                dict(id="codex",available=True),dict(id="pi",available=False)]), patch.object(
                probe, "models",return_value={"models":["org/model"],"status":"ok"}):
            result = policy.probe(dict(probe="models",draft=self.v,revision=1))
            self.assertEqual([r["status"] for r in result["runtimes"]],["disabled","not_installed"])
        with patch.object(probe,"_request") as request, patch.object(adapters,"resolve_runtime_bin",return_value=None):
            self.assertEqual(probe.check(self.v,"pi","org/model"),"not_installed")
            self.assertEqual(probe.check(self.v,"future","org/model"),"unsupported")
            request.assert_not_called()

    def test_current_provider_verified_pairs_drive_dispatch_without_copying_key(self):
        path = self.home / ".fa/provider.json"
        saved = dict(enabled=True, baseUrl=self.v["url"], apiKey=self.v["key"])
        policy._write(path, saved)
        body = dict(probe="report", revision=0, draft=self.v)
        result = policy.probe(dict(body, receipts=self.receipts(["auth", "missing", "ok", "timeout"])))
        self.assertTrue(result["report"]["linked"])
        pick = lambda m: policy.select(m, self.agents, self.agents, {})[0]
        self.assertFalse(pick(self.models[0]))
        policy.save(dict(revision=0,allowed=self.agents,defaultRuntime="opencode"),self.agents)
        self.assertEqual(pick(self.models[0]), "opencode")
        self.assertFalse(pick(self.models[1]))
        self.assertFalse(policy.binding("pi", self.models[0]))
        b = policy.binding("opencode", self.models[0])
        env = {}
        self.assertEqual(policy.configure("opencode", self.models[0], b, env)["key"], saved["apiKey"])
        self.assertNotIn("test-secret", json.dumps(env))
        self.assertFalse(policy.read()["profiles"])
        view = policy.public(policy.read(), self.agents, {}, (), {})
        self.assertEqual(view["linked"]["models"], self.models)
        self.assertNotIn("tag", json.dumps(view))
        self.assertNotIn("test-secret", json.dumps(view) + policy.route_path().read_text())
        for change in (dict(apiKey="changed"), dict(baseUrl=self.v["url"]+"/other"), dict(enabled=False)):
            policy._write(path, dict(saved, **change))
            self.assertFalse(policy.latest_report()["linked"])
            self.assertFalse(policy.managed(self.models[0]))
            with self.assertRaises(policy.InvalidSetting):
                policy.configure("opencode", self.models[0], b, {})
        policy._write(path, saved)
        tampered = json.loads(policy.route_path().read_text())
        tampered["checks"][0]["status"] = "ok"
        policy._write(policy.route_path(), tampered)
        self.assertFalse(policy.active_report())
        self.assertFalse(pick(self.models[0]))

    def test_partial_retest_revokes_only_tested_pair_and_draft_cannot_displace_it(self):
        policy._write(self.home/".fa/provider.json", dict(baseUrl=self.v["url"], apiKey=self.v["key"]))
        policy.probe(dict(probe="report", revision=0, draft=self.v, receipts=self.receipts(["ok"]*4)))
        for key, status in (("other", "auth"), (self.v["key"], "timeout")):
            draft = dict(self.v, key=key, agents=["pi"], models=self.models[:1])
            with patch.object(probe, "check", return_value=status):
                receipt = policy.probe(dict(revision=0, probe="check", draft=draft, agent="pi", model=self.models[0]))
            policy.probe(dict(probe="report", revision=0, draft=draft, receipts=[receipt]))
            self.assertEqual(bool(policy.binding("pi", self.models[0])), key=="other")
            self.assertTrue(policy.binding("pi", self.models[1]))
            self.assertTrue(policy.binding("opencode", self.models[0]))

    def test_linked_execution_uses_scoped_local_token_and_reports_upstream_model(self):
        import runtime_protocols as protocols
        import urllib.request
        api = self.fixture()
        api.actual = "org/different"
        policy._write(self.home/".fa/provider.json", dict(baseUrl=self.v["url"], apiKey=self.v["key"]))
        policy.probe(dict(probe="report", revision=0, draft=self.v, receipts=self.receipts(["ok"]*4)))
        model = self.models[0]
        for rt in self.agents:
            env = {}
            profile = policy.configure(rt, model, policy.binding(rt, model), env)
            with protocols.task_endpoint(profile,rt,model,env,[],self.home) as endpoint:
                self.assertNotIn("test-secret", str(env))
                req = urllib.request.Request(f"http://127.0.0.1:{endpoint.server_port}/v1/chat/completions",
                    data=json.dumps(dict(model=model)).encode(), headers=protocols.headers(rt,endpoint.token))
                with urllib.request.urlopen(req,timeout=3) as response:
                    response.read()
            self.assertEqual(endpoint.actual_model,"org/different")
            self.assertEqual(api.calls[-1][1], "Bearer test-secret")

    def test_local_report_is_not_a_binding(self):
        row = dict(agent="codex",model="org/basic",status="ok",time=1797215290,proof="private")
        path = policy.report_path()
        policy._write(path, dict(host="api.example.org",key="private",checks=[row]))
        view = policy.public(policy.read(),self.agents,{},self.agents,{})
        self.assertEqual(view["report"]["agents"],["codex"])
        self.assertNotIn("private",json.dumps(view["report"]))
        self.assertFalse(policy.managed("org/basic"))
        self.assertFalse(policy.binding("codex","org/basic"))
        policy._write(path, dict(host="api.example.org",checks=[row,row]))
        self.assertIsNone(policy.latest_report())

    def test_siliconflow_chat_catalog_and_output_limits(self):
        with patch.object(probe,"_request",return_value=("ok",'{"data":[{"id":"my-chat"}]}')) as req:
            out = probe.models(dict(self.v,url="https://api.siliconflow.cn/v1"))
            self.assertEqual(out["models"],["my-chat"])
            self.assertEqual(req.call_args.args[1],"/models?type=text&sub_type=chat")
        self.assertEqual(probe._receipt(b'data: {"model":"x","choices":[{"finish_reason":"length"}]}',"x"),"truncated")
        self.assertEqual(probe._native_receipt(b'data: {"type":"response.incomplete"}',"x","responses"),"truncated")

    def test_empty_cert_store_uses_system_roots_with_verification(self):
        import runtime_protocols as protocols
        import ssl
        with patch.object(ssl,"create_default_context") as create, patch.object(Path,"is_file",return_value=True):
            ctx = create.return_value
            ctx.get_ca_certs.return_value=[]
            self.assertIs(protocols.tls_context(),ctx)
            ctx.load_verify_locations.assert_called_once_with(cafile="/etc/ssl/cert.pem")
            ctx.get_ca_certs.return_value=[{}]
            protocols.tls_context()
            self.assertEqual(ctx.load_verify_locations.call_count,1)

    def test_report_accepts_only_complete_probes_and_never_saves_key(self):
        receipts = self.receipts(["missing"]*4)
        body = dict(revision=0,probe="report",draft=self.v)
        with self.assertRaises(policy.InvalidSetting):
            policy.probe(dict(body,receipts=receipts[1:]))
        self.assertFalse(policy.report_path().exists())
        report = policy.probe(dict(body,receipts=receipts))["report"]
        self.assertEqual(len(report["checks"]),4)
        self.assertNotIn("test-secret",policy.report_path().read_text())
        self.assertNotIn("proof",policy.report_path().read_text())
        self.assertFalse(policy.read()["profiles"])
