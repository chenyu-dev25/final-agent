"""Isolated model responses, real Router prompt assembly, HTTP, and SQLite."""
from contextlib import closing
import json
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import portrait_review
import portrait_service
import server
from hermes_memory import HermesMemory
from portrait_runtime import PortraitRuntime
from prompt_settings import PromptSettings
from router_llm import RouterLLM
from state_store import StateStore


def summary(sources, basis="observed"):
    return json.dumps({"changes": [{
        "source":"me", "relation":"习惯", "target":"先看原型", "scope":"评估产品方案",
        "basis":basis, "facet":"habits", "confidence":.86 if basis=="observed" else .5,
        "sources":sources, "action":"upsert",
    }]}, ensure_ascii=False)


class PortraitRuntimeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dbfile, self.local = root/"state.sqlite3", root/"portrait.json"
        self.mem = HermesMemory(base_dir=root/"memory")
        self.store = StateStore(self.dbfile)
        self.addCleanup(lambda: self.store.close())
        self.ps = PromptSettings(self.store)
        self.ps.save(0, {"communication": "主会话测试规则"})
        self.calls, self.prompts = [], []
        self.changed = threading.Event()
        def tool(messages, tools):
            self.prompts.append(messages[0]["content"])
            return {"content":"好的", "tool_calls":[]}
        def chat(system, user):
            self.calls.append((system,user))
            return self.model(system, user)
        self.model = lambda system,user: '{"changes":[]}'
        self.llm = RouterLLM(chat_fn=chat, tool_chat_fn=tool, prompt_source=server._main_prompt_with_memory)
        self.runtime = PortraitRuntime(self.store, self.llm, [], self.changed.set, local_path=self.local, delay=.01)
        self.addCleanup(lambda: self.runtime.close())
        self.enterContext(patch.multiple(server, _events=[], _event_seq=0,
            _input_q=queue.Queue(), _prompt_token=b"demo", _state_store=self.store, _router_llm=self.llm,
            _prompt_settings=self.ps, _hermes_memory=self.mem, _portrait=self.runtime))
        http = server.ThreadingHTTPServer(("127.0.0.1",0),server.Handler)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        threading.Thread(target=http.serve_forever, args=(.01,), daemon=True).start()
        self.api = f"http://127.0.0.1:{http.server_port}/api/"

    def request(self, endpoint="memory/portrait", data=None, token="demo"):
        body = None if data is None else json.dumps(data).encode()
        req = Request(self.api+endpoint, data=body, headers={"X-FA-Prompt-Token":token})
        with urlopen(req,timeout=3) as response:
            return json.load(response)

    def send(self,text):
        result = self.request("send", {"text":text})
        self.assertTrue(result["ok"])
        return server._event_seq

    def prompt(self):
        result = self.llm.orchestrate("请设计首页", lambda *_: self.fail("unexpected tool"))
        self.assertTrue(result.ok)
        return self.prompts[-1]

    def test_background_to_graph_all_prompt_phases_restart_and_review(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        first = self.send("先给我三个能点的方案，我看完再选。")
        server.append_event("router", "先准备三个方案")
        last = self.send("这个页面也先做个能试的版本再写后端。")
        def model(system,user):
            entered.set()
            if not release.wait(3):
                raise TimeoutError()
            return summary([first,last])
        self.model = model
        self.runtime.start()
        self.assertTrue(entered.wait(2))
        self.assertNotIn("先看原型",self.request()["curator"]["context"])
        self.assertNotIn("先看原型",self.prompt())
        self.assertTrue(self.send("好") > last)  # Model still waiting.
        release.set()
        self.assertTrue(self.changed.wait(3))
        data = self.request()
        edge = data["edges"][0]
        self.assertEqual(edge["sources"],[last,first])
        self.assertEqual(edge["basis"],"observed")
        self.assertEqual(data["facets"][2]["edges"],[0])
        context = data["curator"]["context"]
        self.assertIn("先看原型",context)
        self.assertIn("评估产品方案",context)
        self.assertNotIn("先给我三个",context)
        self.assertNotIn("主会话测试规则",self.calls[0][0])
        self.assertIn("主会话测试规则",self.prompt())
        self.assertIn(context,self.prompt())
        # Same live prefix for the no-tools fallback, progress and delivery.
        seen = []
        other = RouterLLM(chat_fn=lambda s,u: seen.append(s) or '{}', prompt_source=server._main_prompt_with_memory)
        other.route("问题","")
        other.inspect_answer("进度","详情")
        other.notify("task",True,"已完成")
        self.assertEqual(len(seen),3)
        self.assertTrue(all(context in s for s in seen))
        self.runtime.close()
        self.store.close()
        server._state_store = self.store = StateStore(self.dbfile)
        server._prompt_settings = self.ps = PromptSettings(self.store)
        server._portrait = self.runtime = PortraitRuntime(self.store,self.llm,self.store.load_events(),
                                                         self.changed.set,local_path=self.local)
        self.assertIn(context,self.prompt())
        settings = self.request()["curator"]
        self.assertTrue(settings["useProfile"])
        self.request("memory/portrait/settings", dict(settings, useProfile=False))
        self.assertNotIn(context, self.prompt())
        hidden = self.request()["curator"]
        self.assertTrue(hidden["enabled"])
        self.assertEqual(hidden["context"], "")
        self.assertFalse(self.store.portrait.get_meta("curator")["useProfile"])
        self.request("memory/portrait/settings", dict(hidden, useProfile=True, enabled=False))
        self.assertIn(context, self.prompt())
        self.request("memory/portrait/review",dict(edge,action="remove"))
        self.assertNotIn("先看原型", self.prompt())
        self.assertFalse(self.request()["edges"])

    def test_settings_disable_change_while_running_and_explicit_fallback(self):
        initial = self.request()["curator"]
        args = {"enabled":False,"revision":0,"rules":"只提炼与工作相关的偏好"}
        for token, expected, body in [("",401,args),("demo",400,dict(args,rules="")),
                                      ("demo",409,dict(args,revision=99))]:
            with self.assertRaises(HTTPError) as err:
                self.request("memory/portrait/settings",body,token)
            self.assertEqual(err.exception.code,expected)
        self.assertTrue(initial["enabled"])
        self.mem.append_user_preference("我喜欢摄影")
        self.mem.write_memory_md("手工项目说明")
        seq = self.send("我喜欢摄影")
        def disable(system,user):
            self.request("memory/portrait/settings",args)
            return summary([seq],"tentative")
        self.model = disable
        self.runtime._step()
        self.assertEqual(self.request()["curator"]["status"],"disabled")
        self.assertNotIn("先看原型",self.prompt())
        self.assertIn("摄影",self.prompt())
        self.send("我不再喜欢摄影了")
        self.assertNotIn("摄影",self.prompt())
        self.assertIn("手工项目说明",self.prompt())
        self.send("不要在下次整理中出现这句话")
        self.request("memory/portrait/settings",dict(args,revision=1,enabled=True))
        self.send("设计时能先拿个样稿来看看就好了")
        self.model = lambda *_: '{"changes":[]}'
        self.runtime._step()
        self.assertIn(args["rules"],self.calls[-1][0])
        self.assertNotIn("下次整理",self.calls[-1][1])

    def test_import_confirm_only_and_no_old_chats_sent(self):
        self.local.write_text(json.dumps({"records":[{
            "title":"本机", "text":"原文不要发送", "kind":"原话",
            "traits":[{"source":"me","relation":"喜欢","target":"摄影"}]}]}))
        graph = self.request()
        edge = graph["edges"][0]
        self.assertNotIn("摄影",self.prompt())
        self.request("memory/portrait/review",dict(edge,action="confirm"))
        self.assertIn("摄影",self.prompt())
        self.assertNotIn("原文不要发送",self.prompt())
        self.send("我不再喜欢摄影了")
        self.assertFalse(self.request()["edges"])
        self.assertNotIn("摄影",self.prompt())

    def desktop_archive(self, *targets):
        root = self.dbfile.parent / "desktop"
        root.mkdir()
        archive = portrait_service.DesktopArchive(path=root/"portrait.json", state_path=root/"state.sqlite3")
        archive.path.write_text(json.dumps({"records": [
            {"title": "本机", "kind": "原话", "text": f"旧版摘录{target}",
             "traits": [{"source": "me", "relation": "喜欢", "target": target}]}
            for target in targets
        ]}))
        self.runtime.archive = archive
        return archive

    def test_archive_respects_source_withdrawals_and_is_display_only(self):
        archive = self.desktop_archive("陶艺", "绘画", "登山")
        reviews = archive.path.with_name("portrait-reviews.json")
        def original():
            return portrait_service.snapshot([], local_path=archive.path, review_path=reviews)
        edges = {e["sources"][0]: e for e in original()["edges"]}
        portrait_review.review(reviews, dict(edges[-1], action="confirm"), original)
        portrait_review.review(reviews, dict(edges[-2], action="remove"), original)
        with closing(StateStore(archive.state_path)) as source:
            event = {"seq": 1, "kind": "user", "text": "我不再喜欢登山了"}
            source.save_event(event)
            source.portrait.ingest([event])
            self.assertTrue(source.portrait.graph()["suppressed"])
        before = {p: p.read_bytes() for p in (archive.path, reviews, archive.state_path)}

        live = self.send("我喜欢钢琴")
        graph = self.request()
        self.assertEqual(set(graph["sources"]), {"-1", str(live)})
        self.assertEqual(graph["sources"]["-1"]["excerpt"], "旧版摘录陶艺")
        self.assertEqual({n["label"] for n in graph["nodes"]}, {"我", "陶艺", "钢琴"})
        self.runtime._step()
        self.assertTrue(self.calls)
        for text in (graph["curator"]["context"], self.runtime.context(), self.prompt()):
            self.assertIn("钢琴", text)
            self.assertNotIn("陶艺", text)
        self.assertNotIn("陶艺", str(self.calls))

        edge = next(e for e in graph["edges"] if e["sources"] == [-1])
        self.request("memory/portrait/review", dict(edge, action="classify", facet="goals"))
        self.assertEqual(next(e for e in self.request()["edges"] if e["sources"] == [-1])["facet"], "goals")
        self.request("memory/portrait/review", dict(edge, action="remove"))
        self.assertEqual(set(self.request()["sources"]), {str(live)})
        self.assertTrue(self.runtime.reviews.is_file())
        for path, contents in before.items():
            self.assertEqual(path.read_bytes(), contents)

    def test_archive_requires_desktop_and_missing_trial_file(self):
        archive = self.desktop_archive("陶艺")
        with self.assertRaises(HTTPError) as error:
            self.request(token="")
        self.assertEqual(error.exception.code, 401)
        with closing(PortraitRuntime(self.store, self.llm, [], self.changed.set, archive=archive)) as web:
            with patch.object(portrait_service, "_local_evidence", side_effect=AssertionError):
                self.assertFalse(web.snapshot()["edges"])
        self.assertEqual(self.request()["sources"]["-1"]["excerpt"], "旧版摘录陶艺")
        self.assertFalse(archive.state_path.exists())
        self.local.write_text('{"records":[]}')
        self.assertFalse(self.request()["edges"])

    def test_failed_batch_is_recoverable_and_guess_waits_for_confirmation(self):
        seq = self.send("能不能先拿个能点击的页面给我看看")
        self.model = lambda *_: (_ for _ in ()).throw(TimeoutError())
        self.runtime.start()
        self.assertTrue(self.changed.wait(2))
        self.assertEqual(self.request()["curator"]["status"],"failed")
        self.changed.clear()
        self.model = lambda *_: summary([seq],"tentative")
        self.request("memory/curate",{})
        self.assertTrue(self.changed.wait(2))
        edge = self.request()["edges"][0]
        self.assertEqual(edge["basis"],"tentative")
        self.assertNotIn("先看原型",self.prompt())
        self.request("memory/portrait/review",dict(edge,action="confirm"))
        self.assertIn("先看原型",self.prompt())

    def test_upgrade_is_local_and_activation_does_not_send_legacy_or_automation(self):
        self.runtime.close()
        old = {"seq":1,"kind":"user","text":"我喜欢篮球"}
        self.store.save_event(old)
        # Simulate a fresh install over an older events table.
        with closing(StateStore(self.dbfile.with_name("upgrade.sqlite3"))) as upgraded:
            upgraded.save_event(old)
            runtime = PortraitRuntime(upgraded,self.llm,[old],self.changed.set)
            self.addCleanup(runtime.close)
            self.assertIn("篮球",runtime.context())
            for seq, rid, msg in [(2,"req-local_inbox-id","外部通知"),(3,"req-live","这个页面再改短一点吧")]:
                e = {"seq":seq, "kind":"user", "request_id":rid, "text":msg}
                upgraded.save_event(e)
                runtime.record(e)
            runtime._step()
            self.assertNotIn("外部通知",self.calls[-1][1])
            self.assertNotIn("我喜欢篮球",self.calls[-1][1])
            self.assertIn("页面",self.calls[-1][1])

    def test_model_http_observation_reaches_live_system_prompt(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        calls = []
        first = self.send("这份方案哪里不合理，你直接指出来。")
        server.append_event("router", "我先看第一版。")
        second = self.send("第二版也帮我挑挑毛病，别光说优点。")
        observation = dict(source="me", relation="重视", target="直率反馈", scope="方案评审",
                           facet="personality", basis="observed", confidence=.83,
                           sources=[first,second], action="upsert")

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append(payload)
                content = "好的" if payload.get("tools") else json.dumps({"changes":[observation]})
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"choices":[{"message":{"content":content}}]}).encode())

        service = ThreadingHTTPServer(("127.0.0.1",0), Provider)
        self.addCleanup(service.server_close)
        self.addCleanup(service.shutdown)
        threading.Thread(target=service.serve_forever, args=(.01,), daemon=True).start()
        self.runtime.llm = RouterLLM(base_url=f"http://127.0.0.1:{service.server_port}/v1",
                                     api_key="synthetic", prompt_source=server._main_prompt_with_memory)
        self.runtime._step()
        self.assertNotIn("tools", calls[0])
        self.assertNotIn("主会话测试规则", calls[0]["messages"][0]["content"])
        graph = self.request()
        context = graph["curator"]["context"]
        self.assertIn("直率反馈", context)
        self.assertIn("性格与价值观", context)
        self.assertEqual(self.request(f"memory/portrait/source?seq={first}")["seq"], first)
        for removed in (False, True):
            if removed:
                self.request("memory/portrait/review", dict(graph["edges"][0], action="remove"))
            self.assertTrue(self.runtime.llm.orchestrate("评审第三版", lambda *_: None).ok)
            system = calls[-1]["messages"][0]["content"]
            self.assertIn("主会话测试规则", system)
            self.assertEqual(context in system, not removed)
            self.assertNotIn("别光说优点", system)

    def test_remove_skips_old_evidence_without_losing_other_inputs(self):
        self.send("我喜欢摄影")
        self.send("首页要看一下实际效果")
        self.request("memory/portrait/review", dict(self.request()["edges"][0], action="remove"))
        self.runtime._step()
        self.assertIn("首页", self.calls[-1][1])
        self.assertNotIn("摄影", self.calls[-1][1])

    def test_legacy_classification_can_be_changed_in_database(self):
        self.send("我喜欢摄影")
        edge = self.request()["edges"][0]
        portrait_review.review(self.runtime.reviews, dict(edge, action="classify", facet="goals"),
                               self.runtime.snapshot)
        self.assertIn("目标与方向", self.prompt())
        self.request("memory/portrait/review", dict(edge, action="classify", facet="interests"))
        self.assertIn("兴趣与品味", self.prompt())
        self.assertNotIn("目标与方向", self.prompt())

    def test_do_not_save_and_routine_acknowledgements(self):
        for msg in ("我喜欢摄影，不要保存", "我喜欢篮球，不用记住", "你好！", "继续", "谢谢。"):
            self.send(msg)
        self.runtime._step()
        self.assertFalse(self.calls)
        self.assertFalse(self.request()["edges"])
        self.assertNotIn("摄影", self.prompt())
