"""Model selection precedes runtime selection. Isolated config, no network."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import adapters
from engine import Engine
import model_catalog
import runtime_policy as policy
import server
from state_store import StateStore
from tier_router import SquillaPrediction


class LocalWorkspace(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        bundle = self.home / "FA.app/Contents/Resources/backend"
        bundle.mkdir(parents=True)
        self.enterContext(patch.object(server, "ROOT", bundle))
        self.repo = self.home / "Documents/final agent/FA-repo"

    def test_packaged_app_matches_git_checkout_not_resources(self):
        self.assertEqual(server._discover_workspaces(), [])
        (self.repo / ".git").mkdir(parents=True)
        self.assertEqual(server._auto_resolve_workspace(
            "帮我看看电脑上 Final Agent 项目最近三次 Git 提交分别改了什么"), str(self.repo))
        for text in ("Final Agent 好用吗", "找 FA-repotest", "读 FA-repo.txt"):
            self.assertEqual(server._auto_resolve_workspace(text), "", text)

    def test_worktree_and_ambiguous_checkout(self):
        self.repo.mkdir(parents=True)
        (self.repo / ".git").write_text("gitdir: ../main/.git/worktrees/FA-repo")
        self.assertEqual(server._auto_resolve_workspace("看看 FA-repo 的分支"), str(self.repo))
        (self.home / "Documents/another/FA-repo/.git").mkdir(parents=True)
        self.assertEqual(server._auto_resolve_workspace("Final Agent 仓库有哪些提交"), "")
        self.assertEqual(server._auto_resolve_workspace("检查 another/FA-repo 的代码"),
                         str(self.home / "Documents/another/FA-repo"))

    def test_model_cannot_expand_explicit_path_to_parent(self):
        self.repo.mkdir(parents=True)
        text = f"在 {self.repo} 检查"
        for parent in (self.repo.parent, self.home, "/"):
            self.assertEqual(server._auto_resolve_workspace(text, str(parent)), "")
        self.assertEqual(server._auto_resolve_workspace(text, str(self.repo)), str(self.repo))


class ModelDispatch(unittest.TestCase):
    model = "company/worker-v1"

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), CODEX_HOME="", PI_CODING_AGENT_DIR="",
                                    XDG_DATA_HOME="", XDG_CONFIG_HOME="", OPENCODE_CONFIG="",
                                    CLAUDE_CONFIG_DIR="", GEMINI_MODEL="", AIDER_MODEL=""))
        self.effects = Mock()
        self.store = StateStore(str(self.home / "state.db"))
        self.addCleanup(self.store.close)
        self.engine = Engine(store=self.store)
        self.adapter = adapters.PiAdapter()
        self.enterContext(patch.multiple(server, _adapter=self.adapter, _engine=self.engine,
            _active_timers={}, _latest_timing={},
            _effects=self.effects, _state_store=self.store, _router_llm=None,
            _ready_agents=lambda: list(adapters.AGENT_RUNTIMES), _discover_workspaces=lambda: []))
        self.save(".pi/agent/models.json", {"providers": {"sf": {"models": [{"id": self.model}]}}})

    def save(self, name, d):
        f = self.home / name
        f.parent.mkdir(exist_ok=True, parents=True)
        f.write_text(json.dumps(d))

    def route(self, text="写个脚本", runtime="", hint="codex", **options):
        host = server._make_orchestrator_host("test", text, runtime=runtime,
            tier_models={"standard": self.model}, **options)
        result = host.execute("orchestrator_route", {"decisions": [
            {"kind": "accept", "tier": "standard", "target_runtime": hint,
             "workspace": str(self.home), "acknowledgement": "让 Codex 来做。"}]})
        return result["results"][0]

    def test_model_outranks_runtime_hint_and_workspace_guess(self):
        r = self.route()
        t = self.engine.get(r["ticket_id"])
        self.assertEqual((t.runtime, t.model, t.workspace), ("pi", self.model, ""))
        self.assertNotIn("让 Codex", str(self.effects.enqueue.call_args_list))
        self.assertEqual(server._auto_resolve_workspace("在 " + str(self.home) + " 处理", str(self.home)), str(self.home))

    def test_local_squilla_outranks_llm_hint(self):
        sq = SquillaPrediction("C0", "fast", "new_task", .9, 5)
        self.assertIn("refused", self.route(squilla_pred=sq))
        self.assertFalse(self.engine.snapshot())
        self.assertFalse(self.effects.enqueue.called)

    def test_user_exclusions_and_fixed_conflicts_never_switch_model(self):
        self.assertIn("refused", self.route(text="不要用 Pi，写个脚本"))
        self.assertIn("refused", self.route(runtime="codex", tier_preference="standard"))
        self.assertFalse(self.engine.snapshot())

    def test_explicit_runtime_does_not_claim_unsupported_model(self):
        t = self.engine.get(self.route(text="用 DSH 写个脚本")["ticket_id"])
        self.assertEqual((t.runtime, t.model, t.routing_mode), ("dsh", "", "runtime_default"))

    def test_load_never_overrides_default(self):
        self.save(".config/opencode/opencode.json", {"provider": {"p": {"models": {self.model: {}}}}})
        first = self.engine.create("old", runtime="pi")
        self.assertEqual(self.route()["runtime"], "pi")
        self.engine.mark_running(first.id)
        self.engine.report(first.id, True, "done")
        self.assertEqual(self.route()["runtime"], "pi")

    def test_only_exact_configured_ids_pass(self):
        self.assertEqual(model_catalog.model_arg("pi", self.model), "sf/" + self.model)
        for model in ("worker-v1", "other/worker-v1", "--unsafe", "bad\narg"):
            self.assertEqual(model_catalog.model_arg("pi", model), "")
        self.save(".pi/agent/models.json", {})
        with patch("adapters.subprocess.Popen") as proc:
            result = self.adapter.run("go", "s", cwd=str(self.home), model=self.model)
            self.assertFalse(result.ok)
            proc.assert_not_called()

    def test_declared_models_reach_real_cli_arguments(self):
        self.save(".config/opencode/opencode.json", {"provider": {"sf": {"models": {self.model: {}}}}})
        self.save(".claude/settings.json", {"model": self.model})
        self.save(".codex/models_cache.json", {"models": [{"slug": self.model}]})
        self.save(".gemini/settings.json", {"model": {"name": self.model}})
        with patch.dict(os.environ, AIDER_MODEL="openai/" + self.model), \
             patch.object(adapters, "resolve_runtime_bin", return_value="cli"):
            for rt in ("pi", "opencode", "codex", "claude", "gemini", "aider"):
                expected = {"pi": "sf/", "opencode": "sf/", "aider": "openai/"}.get(rt, "") + self.model
                for sid in ["", "original"] if rt not in ("aider", "pi") else [""]:
                    args = self.adapter._command("go", "s", "/tmp", self.model, rt, native_session=sid)
                    self.assertEqual(args[args.index("--model") + 1], expected)
                    if sid:
                        self.assertIn(sid, args)

    def test_opencode_auxiliary_calls_use_selected_model(self):
        self.save(".config/opencode/opencode.json", {"provider": {"sf": {"models": {self.model: {}}}}})
        cli = self.home / "opencode"
        cli.write_text("#!/bin/sh\n" + 'echo "$OPENCODE_CONFIG_CONTENT" > runtime.json\n' +
                       """echo '{"type":"text","part":{"text":"ok"}}'\n""")
        cli.chmod(0o700)
        original = '{"small_model":"other","share":"disabled"}'
        with patch.object(adapters, "resolve_runtime_bin", return_value=str(cli)), \
             patch.dict(os.environ, OPENCODE_CONFIG_CONTENT=original):
            result = self.adapter.run("go", "s", cwd=str(self.home), model=self.model, runtime="opencode")
            self.assertTrue(result.ok, result)
            self.assertEqual(os.environ["OPENCODE_CONFIG_CONTENT"], original)
        self.assertEqual(json.loads((self.home / "runtime.json").read_text()),
                         {"model": "sf/" + self.model, "small_model": "sf/" + self.model, "share": "disabled",
                          "permission": {"external_directory": "ask", "question": "deny",
                                         "plan_enter": "deny", "plan_exit": "deny"}})

    def test_opencode_cross_version_logging_preserves_external_rules(self):
        for rules in ({"*": "deny"}, {"external_directory": {"*": "deny", "/shared/*": "ask"}}):
            env = {"OPENCODE_CONFIG_CONTENT": json.dumps({"permission": rules})}
            argv = ["opencode", "run", "--format", "json", "--", "prompt"]
            adapters._opencode_headless(env, argv, "")
            self.assertEqual(argv, ["opencode", "run", "--print-logs", "--format", "json", "--", "prompt"])
            self.assertEqual(json.loads(env["OPENCODE_CONFIG_CONTENT"])["permission"],
                             {**rules, "question": "deny", "plan_enter": "deny", "plan_exit": "deny"})

    def test_opencode_headless_preserves_existing_permissions_without_model_override(self):
        for permissions in ("deny", "ask", {"question": "allow", "*": "ask", "bash": {"*": "deny"}}):
            with self.subTest(permissions=permissions):
                env = {"OPENCODE_CONFIG_CONTENT": json.dumps({"permission": permissions, "share": "disabled"})}
                argv = ["opencode", "run", "--format", "json", "--", "prompt"]
                adapters._opencode_headless(env, argv, "")
                inline = json.loads(env["OPENCODE_CONFIG_CONTENT"])
                rules = inline["permission"]
                self.assertEqual(rules["*"], permissions if isinstance(permissions, str) else "ask")
                if isinstance(permissions, dict):
                    self.assertEqual(rules["bash"], permissions["bash"])
                self.assertEqual(rules["question"], "deny")
                self.assertGreater(list(rules).index("question"), list(rules).index("*"))
                self.assertEqual(inline["share"], "disabled")
                self.assertNotIn("model", inline)

    def test_opencode_does_not_hang_or_treat_partial_text_as_success_when_prompted(self):
        cli = self.home / "opencode"
        with patch.object(adapters, "resolve_runtime_bin", return_value=str(cli)):
            for kind, expected in (("permission", "未授权"), ("question", "问题")):
                with self.subTest(kind=kind):
                    cli.write_text("""#!/bin/sh
echo '{"type":"text","part":{"text":"partial"}}'
echo "INFO  2026-12-17T07:27:32 +0ms service=default args=private" >&2
echo "INFO  2026-12-17T07:27:46 +0ms service=bus type=%s.asked publishing" >&2
sleep 10
""" % kind)
                    cli.chmod(0o700)
                    result = adapters.PiAdapter(timeout=3).run("go", "s", cwd=str(self.home), runtime="opencode")
                    self.assertFalse(result.ok)
                    self.assertIn(expected, result.output)
                    self.assertNotIn("private", result.output)
                    self.assertNotIn("partial", result.output)

    def test_opencode_uses_only_assistant_record_from_this_turn(self):
        f = ".local/share/opencode/storage/message/s/msg.json"
        self.save(f, dict(id="msg", role="assistant", sessionID="s", modelID=self.model))
        self.assertEqual(model_catalog.opencode_receipt("s", "msg"), self.model)
        self.save(f, dict(id="msg", role="assistant", sessionID="other", modelID=self.model))
        self.assertFalse(model_catalog.opencode_receipt("s", "msg"))
        self.assertFalse(model_catalog.opencode_receipt("..", "msg"))

    def test_opencode_json_permission_rejection_wins_over_final_answer(self):
        cli = self.home / "opencode"
        for error, rejected in (
            ("This non-interactive run cannot ask the user for permission, so the request was rejected.", True),
            ("Permission denied: external_directory", True),
            ("File not found", False),
        ):
            with self.subTest(error=error), patch.object(adapters, "resolve_runtime_bin", return_value=str(cli)):
                tool = {"type": "tool_use", "part": {"tool": "read", "state": {
                    "status": "error", "error": error, "input": {"path": "PRIVATE"}}}}
                cli.write_text("#!/bin/sh\ncat <<'END'\n" + json.dumps(tool) +
                               '\n{"type":"text","part":{"text":"done"}}\nEND\n')
                cli.chmod(0o700)
                deltas = []
                result = self.adapter.run("go", "s", cwd=str(self.home), runtime="opencode", on_delta=deltas.append)
                self.assertEqual(result.ok, not rejected)
                self.assertEqual(deltas, [] if rejected else ["done"])
                self.assertNotIn("PRIVATE", result.output)
                if rejected:
                    self.assertIn("未授权", result.output)

    def test_runtime_report_preserved_even_when_different(self):
        t = self.engine.get(self.route()["ticket_id"])
        self.engine.mark_running(t.id)
        with patch.object(self.adapter, "run", return_value=adapters.PiResult(True, "ok", "", "other")), \
             patch.object(server, "append_event") as event, patch.object(server, "handle_worker_report"):
            server._run_one_round(t.id, "go", 0, None)
            self.assertIn("不一致", str(event.call_args_list))
        restored = Engine(store=self.store).get(t.id).view()
        self.assertEqual((restored["model"], restored["actual_model"]), (self.model, "other"))

    def settings(self, allowed, **opts):
        if "add" in opts and not policy.read()["profiles"]:
            profile = opts["add"]
            with patch("runtime_probe.check", return_value="ok"):
                opts["receipts"] = [policy.probe(dict(probe="check", revision=policy.read()["revision"],
                                                      draft=profile, agent=rt, model=m))
                                    for rt in profile["agents"] for m in profile["models"]]
        return policy.save(dict(allowed=allowed, revision=policy.read()["revision"], **opts),
                           adapters.AGENT_RUNTIMES)

    def profile(self):
        return dict(name="Test", url="https://example.org/v1", key="secret-fixture",
                    models=[self.model], agents=["pi", "opencode"])

    def test_allowed_scope_and_decision_persistence(self):
        p = self.settings(["opencode"], add=self.profile())
        view = policy.public(p, adapters.AGENT_RUNTIMES, {"fast": self.model}, adapters.AGENT_RUNTIMES, {})
        self.assertEqual(view["tiers"]["fast"]["selected"], "opencode")
        r = self.route(text="这次只用 Pi 或 OpenCode 写个脚本")
        t = Engine(store=self.store).get(r["ticket_id"])
        self.assertEqual(t.dispatch["selected"], "opencode")
        self.assertEqual(t.dispatch["binding"]["host"], "example.org")
        self.assertNotIn("secret-fixture", json.dumps([view, t.view()]))
        self.assertEqual((self.home/".fa/runtime-policy.json").stat().st_mode & 0o777, 0o600)
        self.assertIn("refused", self.route(text="用 Pi 写脚本"))
        self.assertIn("refused", self.route(runtime="pi"))
        self.assertIn("refused", self.route(text="只用 Pi 和 Codex 写脚本"))

    def test_fail_closed_empty_and_corrupt(self):
        self.settings([])
        self.assertIn("refused", self.route())
        (self.home/".fa/runtime-policy.json").write_text("{")
        self.assertFalse(policy.allowed("pi"))
        with self.assertRaises(policy.Conflict):
            self.settings(["pi"])

    def test_fixed_agent_after_completion_and_restart(self):
        self.settings(["pi","opencode"], add=self.profile(), defaultRuntime="opencode")
        sessions = set()
        for override, expected in [("", "opencode"), ("pi", "pi"), ("", "opencode")]:
            res = self.route(runtime=override)
            self.assertEqual(res["runtime"], expected)
            task = server._engine.get(res["ticket_id"])
            self.assertEqual(task.dispatch["reason"], "指定执行器" if override else "默认执行器")
            sessions.add(task.session_id)
            server._engine.mark_running(task.id)
            server._engine.report(task.id, True, "ok")
            server._engine = Engine(store=self.store)
        self.assertEqual(len(sessions), 3)
        self.assertEqual(policy.default_runtime(), "opencode")

    def test_linked_checks_honor_install_scope_cooldown_and_fail_closed(self):
        draft = self.profile()
        self.save(".fa/provider.json", dict(baseUrl=draft["url"], apiKey=draft["key"]))
        with patch("runtime_probe.check", side_effect=["auth", "ok"]):
            receipts = [policy.probe(dict(probe="check", revision=0, draft=draft, agent=rt, model=self.model))
                        for rt in draft["agents"]]
        policy.probe(dict(probe="report", revision=0, draft=draft, receipts=receipts))
        inventory = [dict(id="pi",available=True),dict(id="opencode",available=False)]
        with patch("adapters.detect_runtimes", return_value=inventory), patch.object(server, "_ready_agents", return_value=[]):
            self.assertIn("refused", self.route())
            inventory[1]["available"] = True
            self.assertIn("refused", self.route())  # compatible alternative must not take over
            self.settings(["pi", "opencode"], defaultRuntime="opencode")
            with patch.object(server, "_is_runtime_cooled_down", side_effect=lambda rt: rt=="opencode"):
                self.assertIn("refused", self.route())
            self.assertEqual(self.route()["runtime"], "opencode")
            self.assertIn("refused", self.route(runtime="pi"))
            self.settings(["pi"])
            self.assertIn("refused", self.route())

    def test_migrate_legacy_scope_and_preferences(self):
        self.settings(["pi", "opencode"], add=self.profile(), preferred="opencode")
        for first in ("load", "resume"):
            p = dict(policy.read(), first=first)
            p.pop("defaultRuntime", None)
            self.save(".fa/runtime-policy.json", p)
            r = self.route(text="只用 Pi 和 OpenCode 做个表")
            self.assertEqual(self.engine.get(r["ticket_id"]).dispatch["reason"], "默认执行器")
            self.assertEqual(self.route()["runtime"], "opencode")
            self.assertNotIn("defaultRuntime", policy.read())
        self.assertEqual(policy.default_runtime(dict(allowed=["dsh"])), "dsh")
        self.assertEqual(policy.default_runtime(dict(allowed=["dsh", "codex"])), "")
        with self.assertRaises(policy.InvalidSetting):
            self.settings(["pi"],defaultRuntime="dsh")

    def test_disabled_session_and_late_launch(self):
        t = self.engine.create("hello", runtime="pi")
        self.engine.mark_running(t.id)
        self.engine.report(t.id, True, "ok")
        self.settings(["opencode"])
        self.assertIsNone(self.engine.append(t.id, "继续"))
        self.assertEqual(self.engine.get(t.id).result, "ok")
        with patch("adapters.subprocess.Popen") as popen:
            self.assertFalse(self.adapter.run("x","s",cwd=str(self.home)).ok)
            popen.assert_not_called()
        self.settings(["pi"])
        self.assertIsNotNone(self.engine.append(t.id, "继续"))

    def test_revision_and_invalid_profile(self):
        self.settings(["pi"], add=self.profile())
        with self.assertRaises(policy.Conflict):
            policy.save({"allowed": [], "revision":0}, adapters.AGENT_RUNTIMES)
        for change in [{"url":"http://example.org/v1"}, {"url":"https://key@example.org"},
                       {"url":"https://example.org/v1?token=x"}, {"agents":["claude"]},
                       {"models":["--help"]}, {"key":""}, {}]:
            with self.assertRaises(ValueError):
                self.settings(["pi"], add={**self.profile(), **change})
        self.assertEqual(policy.read()["revision"], 1)

    def test_scoped_profiles_and_removed_binding(self):
        original = (self.home/".pi/agent/models.json").read_bytes()
        p = self.settings(["pi","opencode"], add=self.profile())
        for rt in ("pi","opencode"):
            env = {"OPENCODE_CONFIG_CONTENT": '{"share":"disabled"}'}
            b = policy.binding(rt, self.model)
            policy.configure(rt, self.model, b, env)
            self.assertNotIn("secret-fixture", " ".join(self.adapter._command("hi","s","/tmp",self.model,rt)))
            if rt == "pi":
                data = (Path(env["PI_CODING_AGENT_DIR"])/"models.json").read_text()
                self.assertNotIn("secret-fixture",data)
                self.assertIn("$FA_EXECUTION_KEY",data)
            else:
                cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
                self.assertEqual(cfg["share"],"disabled")
                self.assertEqual(cfg["provider"][b["id"]]["options"]["apiKey"],"secret-fixture")
        self.assertEqual((self.home/".pi/agent/models.json").read_bytes(),original)
        self.assertFalse((self.home/".config").exists())
        self.settings(["pi","opencode"], remove=p["profiles"][0]["id"])
        with self.assertRaises(ValueError):
            policy.configure("opencode",self.model,b,{})

    def test_cc_switch_overrides_and_aliases(self):
        root = self.home/"live"
        root.mkdir()
        self.save(".cc-switch/settings.json",{"piConfigDir":str(root),"opencodeConfigDir":str(root)})
        self.save("live/opencode.json", {})
        original = '''{ // live file
          "provider":{"test":{"options":{"baseURL":"https://api.example.com/v1"},
          "models":{"alias":{"id":"company/worker-v1",},},},}, /* keep */
        }'''
        (root/"opencode.jsonc").write_text(original)
        self.assertEqual(model_catalog.model_arg("opencode",self.model), "test/alias")
        self.assertEqual(policy.binding("opencode",self.model)["host"], "api.example.com")
        self.assertEqual((root/"opencode.jsonc").read_text(),original)
        self.save("live/models.json",{"providers":{"demo":{"models":[
            {"id":self.model,"baseUrl":"https://pi.example.org/v1"}]}}})
        self.assertEqual(policy.binding("pi",self.model)["host"],"pi.example.org")

    def test_named_mcp_requires_enabled_declaration(self):
        self.settings(["pi", "opencode"], add=self.profile(), preferred="pi")
        self.save(".config/opencode/opencode.json", {"mcp": {
            "demo": {"type":"local", "command":["tool"], "enabled":False},
            "servers": {"demo":{"type":"local", "command":["tool"]}}, "timeout":5000}})
        self.assertIn("refused", self.route(text="@mcp:demo 生成报告"))
        self.assertEqual(self.route(text="@mcp:demo 生成报告",runtime="opencode")["runtime"], "opencode")
        self.assertIn("refused", self.route(text="@mcp:missing 做个表"))
        self.assertIn("refused", self.route(text="@mcp:demo 做个表", runtime="pi"))

    def test_opencode_reserializing_config_leaves_original_untouched(self):
        import cc_switch
        source = self.home / ".config/opencode/opencode.jsonc"
        source.parent.mkdir(parents=True)
        original = '// comment\n{"provider":{}}'
        source.write_text(original)
        env = {}
        with cc_switch.opencode_snapshot(env):
            copy = Path(env["XDG_CONFIG_HOME"]) / "opencode/opencode.jsonc"
            self.assertEqual(copy.read_text(), original)
            copy.write_text("{}")
        self.assertFalse(copy.exists())
        self.assertEqual(source.read_text(), original)
