"""Vision constraints complement difficulty classification without changing the selected Agent."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from engine import Engine
import runtime_protocols as protocol
import server


MODELS = {tier: val["model"] for tier, val in server.TIER_DEFAULTS.items()}


def binding(model):
    return dict(source="FA", host="api.siliconflow.cn", provider="SF", id="fa-a", arg=model)


class ImageRouting(unittest.TestCase):
    def setUp(self):
        self.policy = server.runtime_policy
        self.enterContext(patch.object(self.policy, "for_dispatch", return_value={}))
        self.lookup = self.enterContext(patch.object(self.policy, "binding", side_effect=lambda rt, m, p: binding(m)))
        self.select = self.enterContext(patch.object(self.policy, "select", side_effect=lambda m, *args, **kw:
                                                    ("dsh", {"binding": binding(m)})))

    def route(self, tier, *, mode="auto", current=None, mapping=None):
        model = MODELS[tier]
        return server._image_route("dsh", tier, mode, model, mapping or MODELS,
                                   {"binding": current or binding(model)}, "请看这张图")

    def test_only_verified_higher_vision_tiers_are_eligible(self):
        for original, expected in [("fast", "standard"), ("pro", "flagship")]:
            with self.subTest(original=original):
                change = self.route(original)
                self.assertEqual(change["tier"], expected)
                self.assertEqual(change["model"], MODELS[expected])
                self.assertEqual(change["dispatch"]["binding"], binding(MODELS[expected]))
                self.assertEqual(self.select.call_args.kwargs["explicit"], "dsh")
        self.assertIsNone(self.route("standard"))
        self.assertIsNone(self.route("flagship"))

    def test_no_implicit_switch_for_pin_or_unknown_endpoint(self):
        for mode in ("fixed", "runtime_default"):
            with self.assertRaises(server.ImageRouteUnavailable):
                self.route("fast", mode=mode)
        for options in [dict(host="other.example"), dict(source="本机")]:
            self.assertIsNone(self.route("fast", current=dict(binding(MODELS["fast"]), **options)))
        with self.assertRaises(server.ImageRouteUnavailable):
            self.route("pro", mapping=dict(MODELS, flagship="custom"))
        self.select.assert_not_called()

    def test_declines_wrong_provider_agent_or_unverified_binding(self):
        self.lookup.side_effect = lambda rt, m, p: binding(m) if m == MODELS["fast"] else dict(binding(m), id="fa-b")
        with self.assertRaises(server.ImageRouteUnavailable):
            self.route("fast")
        self.select.assert_not_called()
        self.lookup.side_effect = lambda rt, m, p: binding(m)
        self.select.side_effect = None
        for result in [("pi", {"binding": binding(MODELS["flagship"])}), ("dsh", {})]:
            self.select.return_value = result
            with self.assertRaises(server.ImageRouteUnavailable):
                self.route("pro")

    def test_late_image_keeps_session_and_respects_cancellation(self):
        engine = Engine()
        for resume in (True, False):
            task = engine.create("工单", runtime="dsh", tier="fast", model=MODELS["fast"])
            engine.mark_running(task.id)
            snapshot = engine.worker_snapshot(task.id)
            changed = engine.bind_image_model(snapshot, **self.route("fast"), resuming=resume)
            self.assertEqual(changed.session_id, snapshot.session_id)
            self.assertEqual(changed.session_model, MODELS["fast"] if resume else "")
            self.assertEqual(changed.model, MODELS["standard"])
            self.assertIsNone(engine.bind_image_model(snapshot, **self.route("fast"), resuming=resume))
            stale = engine.worker_snapshot(task.id)
            engine.begin_stop(task.id)
            self.assertIsNone(engine.bind_image_model(stale, **self.route("pro"), resuming=resume))

    def test_selected_image_question_goes_to_original_worker(self):
        engine = Engine()
        task = engine.create("用户问题", runtime="dsh", source_type="local_inbox")
        router = Mock(supports_tools=True)
        with patch.multiple(server, _engine=engine, _router_llm=router), patch.object(server, "_continue_task") as follow:
            server.handle_line("刚才截图里写了什么？", "req-1", task_hint=task.id, allow_local_inbox_context=True)
            follow.assert_called_once_with(task.id, "刚才截图里写了什么？", "req-1", "", None)
            router.orchestrate.assert_not_called()

    def test_opencode_text_followup_keeps_vision_without_requiring_a_new_image(self):
        profile = dict(id="fa-a", name="sf", url="https://api.siliconflow.cn/v1")
        with tempfile.TemporaryDirectory() as tmp:
            for tier in ("standard", "fast"):
                env, m = {}, MODELS[tier]
                with protocol.task_endpoint(profile, "opencode", m, env, [], Path(tmp)) as relay:
                    models = json.loads(env["OPENCODE_CONFIG_CONTENT"])["provider"]["fa-a"]["models"]
                    self.assertEqual(models[m].get("attachment", False), tier == "standard")
                    self.assertEqual(relay.expected_images, 0)

    def test_dsh_runtime_snapshot_does_not_hide_or_reuse_images(self):
        image = dict(role="user", content=[dict(type="image_url", image_url={"url": "data:image/png;base64,YQ=="})] * 2)
        context = dict(role="user", content=protocol._DSH_CONTEXT_HEADER + "\n\nworkspace")
        def count(*turns, runtime="dsh-chat"):
            return protocol._user_image_count(dict(messages=list(turns)), runtime=runtime)
        self.assertEqual(count(image, context), 2)
        self.assertEqual(count(image, context, runtime="opencode"), 0)
        self.assertEqual(count(image, dict(role="user", content="Current runtime context.")), 0)
        for role in ("tool", "assistant", "user"):
            self.assertEqual(count(image, dict(role=role, content="later turn"), context), 0)
