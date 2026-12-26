from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

import artifacts
import goal_watch
import server
import tier_router
from assistant_desk import Desk, attention
from assistant_features import build_digest
from engine import Engine
from verifier import verify_task_result


class DeskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.d = Desk(self.tmp/"notes")
        self.e = Engine()
        self.enterContext(patch('engine.runtime_policy.allowed', return_value=True))
        self.enterContext(patch.object(server, "_desk", self.d))
        self.t = self.e.create("请生成报告 report.md", workspace=str(self.tmp), runtime="pi")
        self.e.report(self.t.id, True, "待补充", artifacts=[])

    def test_link_missing_and_unverified_test_output(self):
        v = verify_task_result(task_id='a', prompt='帮忙发一下后端仓库链接', result_text='没有权限，拿不到链接')
        self.assertEqual(v["goal"],'blocked')
        self.assertEqual(v['verdict'],'unproven')
        self.assertEqual(attention(dict(state="completed",verification=v)), "目标未达成")
        v = verify_task_result(task_id='b', prompt='跑完十二项测试', result_text='测试全部通过 12 passed')
        self.assertNotEqual(v["verdict"], "verified")
        self.assertFalse(next(x for x in v["checks"] if x["kind"] == "test_receipt")["ok"])

    def test_attention_beats_running(self):
        rows = [dict(state="running",id=i) for i in range(4)] + [dict(state="failed",id=5)]
        self.assertEqual(build_digest(inbox_data={}, tasks=rows)["focusTasks"][0]["id"],"5")

    def test_filter_off_on_protected_messages_disable_failure(self):
        jm = Mock()
        git = Mock()
        git.list_candidates.return_value = []
        samples = [dict(id=i,status="pending",text="谢谢",**opts) for i,opts in enumerate(
            [{},{"mentioned":True},{"attachments":[1]},{"messageCount":2}])]
        samples += [dict(id=4,status="pending",text="谢谢，帮我改代码")]
        jm.list_candidates.return_value = dict(candidates=samples)
        self.enterContext(patch.multiple(server,_local_inbox_source=jm,_git_source=git))
        with patch.object(self.d.triage,"scores",return_value=[(1,.2)]) as score:
            self.assertEqual(server.list_unified_inbox()["counts"]["pending"],5)
            score.assert_not_called()
            self.d.change(dict(op='prefs',key='filter',value=True))
            self.assertEqual(server.list_unified_inbox()["sourceCounts"]["all"],4)
            self.assertEqual([r['id'] for r in server.list_unified_inbox(priority='folded')['candidates']],[0])
            self.assertEqual(score.call_count,1)
            self.assertFalse(any(r.get('folded') for r in samples))
            self.d.triage.cache.clear()
            score.side_effect = RuntimeError()
            self.assertEqual(server.list_unified_inbox()["counts"]["pending"],5)
            self.d.change(dict(op='prefs',key='filter',value=False))
            self.assertEqual(server.list_unified_inbox()["priorityCounts"]["folded"],0)
        self.assertFalse(jm.mark_ignored.called)

    def test_local_bge(self):
        if not tier_router.default_squilla_asset_root().is_dir():
            self.skipTest("local BGE unavailable")
        samples = [dict(status="pending",source="local_inbox",text=text) for text in
                   ("已收到，谢谢","谢谢大家","谢谢，麻烦发一下","收到我看看","谢谢，今天上线")]
        self.d.triage.classify(samples)
        self.assertEqual([bool(c.get("folded")) for c in samples],[True,True,False,False,False])

    def test_decisions_goals_context_carry_and_restart(self):
        for op in ("goal","decision"):
            self.d.change(dict(op=op,text=op+" 示例"))
        s=self.d.snapshot()
        self.d.change(dict(op='carry', id=s['goals'][0]['id']))
        self.d.change(dict(op='carry', id=s['goals'][0]['id']))
        fresh=Desk(self.d.root)
        self.assertEqual(len(fresh.snapshot()['next']),1)
        self.assertIn("decision 示例",fresh.context([]))
        self.assertIn("goal 示例",fresh.context([]))
        fresh.change(dict(op='prefs',key='context',value=False))
        self.assertEqual(fresh.context([]),"")
        self.assertIn("decision 示例",(self.d.root/(date.today().isoformat()+'.md')).read_text())

    def test_legacy_brief_stays_on_disk_without_reactivating_schedule(self):
        self.d.data["prefs"].update(brief=True, routing=False, filter=True, context=False)
        title = "2026-12-18 周复盘"
        self.d.data["reports"] = {title: {"title": title, "body": "旧记录"}}
        self.d._save()
        fresh = Desk(self.d.root)
        self.assertEqual(fresh.snapshot()["prefs"], {"filter": True, "context": False})
        self.assertNotIn("reports", fresh.snapshot())
        for k in ("brief", "routing"):
            with self.assertRaises(ValueError):
                fresh.change(dict(op="prefs", key=k, value=True))
        fresh.change(dict(op="prefs", key="filter", value=False))
        self.assertEqual(json.loads(fresh.path.read_text())["reports"], self.d.data["reports"])

    def test_restart_hides_only_old_automatic_briefs_without_reusing_seq(self):
        events = [dict(seq=1, kind="user", text="日终总结"),
                  dict(seq=2, kind="router", text="日终总结", purpose="result"),
                  dict(seq=3, kind="router", text="日终总结", purpose="brief")]
        with patch.object(server, "_events", []), patch.object(server, "_event_seq", 0), \
                patch.object(server, "_state_store", None), patch.object(server, "_portrait", None):
            server._restore_events(events)
            self.assertEqual(server._events, events[:2])
            with patch.object(server, "_engine", self.e):
                self.assertEqual(server._router_context(), [
                    {"role": "user", "content": "日终总结"},
                    {"role": "assistant", "content": "日终总结"},
                ])
            server.append_event("user", "继续")
            self.assertEqual(server._events[-1]["seq"], 4)

    def test_legacy_digest_preserves_user_questions_and_explicit_replies(self):
        from router_llm import build_fallback_digest_a2ui
        digest = build_fallback_digest_a2ui({})
        generated = digest.replace("今日工作面简报", "今日判断").replace("优先关注动态", "重点事项归类")
        self.assertTrue(server._retired_brief(dict(kind="router", text=digest)))
        self.assertTrue(server._retired_brief(dict(kind="router", text=generated)))
        self.assertTrue(server._retired_brief(dict(kind="digest", text="历史简报")))
        for attrs in [dict(kind="user"), dict(kind="router", request_id="r"),
                      dict(kind="router", purpose="answer"), dict(kind="delivery")]:
            self.assertFalse(server._retired_brief(dict(text=generated, **attrs)))
        self.assertFalse(server._retired_brief(dict(kind="router", text="今日判断")))
        self.assertFalse(server._retired_brief(dict(kind="router", text="```a2ui\n今日判断\n```")))

    def test_proposals_not_silent_and_reversible(self):
        self.d.record(self.t,{})
        self.d.record(self.t,{})
        self.assertFalse(self.d.snapshot()['proposals'])
        t=self.e.create('撰写报告')
        self.e.report(t.id,False,"失败")
        self.d.record(t,{})
        prop=self.d.snapshot()['proposals'][0]
        self.assertNotIn(prop['rule'],self.d.context([]))
        self.d.change(dict(op="accept",id=prop["id"]))
        self.assertIn(prop['rule'],self.d.context([]))
        self.d.change(dict(op="revoke",id=prop["id"]))
        self.d.change(dict(op="ignore",id=prop["id"]))
        self.assertNotIn(prop['rule'],self.d.context([]))

    def test_type_floor_and_fixed_choice(self):
        route = lambda text,pref='auto':tier_router.resolve_tier_and_model(text,tier_preference=pref,use_squilla=False,llm_tier='fast')
        self.assertEqual(route("请审查代码").tier,'pro')
        self.assertEqual(route("请修复代码").tier,'standard')
        self.assertEqual(route("撰写短视频脚本").tier,'fast')
        self.assertEqual(route("修复部署脚本").tier,'standard')
        self.assertEqual(route("请审查代码","fast").tier,'fast')

    def start(self, rounds=2):
        goal_watch.configure(self.d,self.t,dict(files="report.md",rounds=rounds))
        goal_watch.advance(self.d,self.e,self.t.id,lambda _:None,user=True)

    def finish(self, content=None):
        self.assertIn('report.md', self.e.claim_round(self.t.id))
        before=artifacts.snapshot_workspace(str(self.tmp))
        if content:
            (self.tmp/'report.md').write_text(content)
        changes=artifacts.diff_manifest(before,artifacts.snapshot_workspace(str(self.tmp)),self.t.id,self.t.round)
        self.e.report(self.t.id,True,'已处理',artifacts=changes)
        return goal_watch.advance(self.d,self.e,self.t.id,lambda _:None)

    def test_missing_then_recheck_and_version(self):
        orig=self.t.session_id
        self.start()
        self.assertIn("已核对", self.finish("真实报告"))
        self.assertEqual(self.t.session_id,orig)
        self.assertEqual(self.t.round,1)
        self.assertEqual(len(self.e.snapshot()),1)
        (self.tmp/'report.md').write_text('后续修改了内容')
        self.assertEqual(goal_watch.evidence(self.t,'report.md'),'')

    def test_stagnation(self):
        self.start(4)
        self.finish()
        self.assertIn("无进展",self.finish())
        self.assertFalse(self.e.has_appends(self.t.id))

    def test_budget(self):
        self.start(1)
        self.assertIn("预算已用完",self.finish())
        self.assertFalse(self.e.has_appends(self.t.id))

    def test_restart_no_replay(self):
        self.start()
        fresh=Desk(self.d.root)
        goal_watch.recover(fresh)
        p=fresh.snapshot()["plans"][self.t.id]
        self.assertFalse(p["active"])
        self.assertTrue(p["history"])
        launch=Mock()
        goal_watch.advance(fresh,self.e,self.t.id,launch)
        launch.assert_not_called()

    def test_invalid_paths(self):
        for name in ('../foo.txt','/etc/passwd','.env','xx;foo.py'):
            with self.assertRaises(ValueError):
                goal_watch.configure(self.d,self.t,dict(files=name))

    def test_end_to_end_retry_uses_same_session_and_actual_artifact(self):
        calls=[]
        def generate(text, session_id, **kw):
            calls.append(session_id)
            if len(calls)==2:
                (self.tmp/'report.md').write_text("验收全文")
            else:
                (self.tmp/'report.md').write_text("不达标的草案")
            return server.adapters.PiResult(True, "已生成报告", str(self.tmp))
        self.enterContext(patch.multiple(server,_engine=self.e,_adapter=Mock(run=generate),
             _router_llm=None,_state_store=None,_events=[],_event_seq=0,_get_memory=Mock(),
             _enqueue_launch=Mock(),_portrait=None))
        goal_watch.configure(self.d,self.t,dict(files="report.md",anchor="验收全文",rounds=2))
        goal_watch.advance(self.d,self.e,self.t.id,server._enqueue_launch,user=True)
        server.run_task_rounds(self.t.id)
        plan = self.d.snapshot()["plans"][self.t.id]
        self.assertEqual(calls,[self.t.session_id]*2)
        self.assertIn("已核对",plan['status'])
        self.assertEqual(len(plan["history"]),3)
        self.assertEqual(len(self.d.snapshot()["days"][0]["runs"]),2)
        self.assertEqual(self.t.state,'completed')

    def test_trial_does_not_sync_until_enabled(self):
        import os
        from local_inbox_source import LocalInboxSource
        with patch.dict(os.environ,FA_ASSISTANT_TRIAL="1"):
            src = LocalInboxSource(dsh_db_path=self.tmp/'absent',state_path=self.tmp/'local')
            self.assertFalse(src.sync()["synced"])
            self.assertFalse(src.get_config()["enabled"])
            with self.assertRaises(OSError):
                src.update_config(dict(enabled=True))
            self.assertFalse(src.sync()["synced"])
            self.assertFalse(src.get_config()["enabled"])
            self.assertFalse((self.tmp / "local").exists())

    def test_pause_no_further_dispatch(self):
        self.start()
        goal_watch.configure(self.d,self.t,dict(op="pause"))
        self.assertIsNone(self.finish())
        self.assertFalse(self.e.has_appends(self.t.id))

    def test_change_does_not_repeat_after_restart_or_stale_input(self):
        self.d.change(dict(op="decision",text="改动前先复核"))
        self.d.change(dict(op='forget',date=date.today().isoformat(),text='改动前先复核'))
        self.assertNotIn("改动前先复核",Desk(self.d.root).context([]))
        self.assertIsNone(self.e.append(self.t.id,"不能执行",expected_idle=(1,self.t.session_id)))
