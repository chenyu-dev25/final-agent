"""Session opening never dispatches a worker, guesses a recent ID or runs user text."""
import json
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import adapters
import engine
import native_session as native
import runtime_policy
import runtime_protocols
import server
from state_store import StateStore


class NativeOpenTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = self.enterContext(closing(StateStore(self.root / "db.sqlite")))
        self.engine = engine.Engine(store=self.store)
        self.enterContext(patch.object(runtime_policy, "_root", return_value=self.root))
        self.enterContext(patch.object(adapters, "resolve_runtime_bin", side_effect=lambda rt: "/bin/" + rt))
        self.launch = self.enterContext(patch.object(native, "_terminal"))
        self.web = self.enterContext(patch.object(native, "_dsh_web", return_value="local"))
        self.enterContext(patch.object(native.subprocess, "run"))

    def create(self, runtime, sid="", **kw):
        t = self.engine.create("untrusted message", runtime=runtime, workspace=str(self.root), **kw)
        if sid:
            self.store.bind_runtime_session(t.session_id, runtime, sid)
        return dict(task_id=t.id, session_id=t.session_id)

    def test_private_home_and_handoff_after_restart(self):
        pid = "localproxy-dsh-0123456789abcdef"
        root = runtime_protocols.session_root(self.root, "dsh", pid, "org/model")
        root.mkdir(parents=True)
        ref = self.create("dsh", "session-abc", model="org/model", dispatch={"binding": {"id": pid}})
        self.engine.report(ref["task_id"], True, "report")
        task = self.engine.switch_runtime(ref["task_id"], "claude", "brief")
        self.store.bind_runtime_session(task.session_id, "claude", "session-new")
        restored = engine.Engine(store=self.store)
        native.open_native(restored, self.store, ref)
        self.web.assert_called_once_with("/bin/dsh", root, "session-abc")
        current = dict(ref, session_id=task.session_id)
        native.open_native(restored, self.store, current)
        self.launch.assert_called_once_with(["/bin/claude", "--resume", "session-new"], self.root, {})
        self.assertEqual(len(restored.snapshot()), 1)

    def test_changed_model_reopens_original_home_even_after_handoff(self):
        pid = "fa-0123456789abcdef"
        for rt in ("codex", "dsh"):
            with self.subTest(runtime=rt):
                sid = "session-" + rt
                ref = self.create(rt, sid, model="org/initial", dispatch={"binding": {"id": pid}})
                tid = ref["task_id"]
                self.engine.report(tid, True, "done")
                self.engine.append(tid, "retry", redo=True)
                self.engine.claim_round(tid, plan_route=lambda task: dict(session_model=task.model, model="org/new"))
                self.engine.report(tid, True, "updated")
                root = runtime_protocols.session_root(self.root, rt, pid, "org/initial")
                root.mkdir(parents=True)
                # The new model's home may also exist and contain unrelated sessions.
                runtime_protocols.session_root(self.root, rt, pid, "org/new").mkdir()
                restored = engine.Engine(store=self.store)
                for handoff in (False, True):
                    if handoff:
                        new = restored.switch_runtime(tid, "claude", "handoff")
                        self.assertFalse(new.session_model)
                        restored = engine.Engine(store=self.store)
                    native.open_native(restored, self.store, ref)
                    if rt == "dsh":
                        self.web.assert_called_with("/bin/dsh", root, sid)
                    else:
                        argv, _, env = self.launch.call_args.args
                        self.assertEqual(Path(env["CODEX_HOME"]), root)
                        self.assertIn("org/new", argv)
                        self.assertIn(sid, argv)

    def test_pi_uses_exact_file(self):
        ref = self.create("pi")
        file = self.root / "sessions" / ("run_" + ref["session_id"] + ".jsonl")
        file.parent.mkdir()
        with self.assertRaises(ValueError):
            native.open_native(self.engine, self.store, ref)
        file.write_text(json.dumps(dict(type="session", id=ref["session_id"], cwd=str(self.root))))
        native.open_native(self.engine, self.store, ref)
        self.launch.assert_called_once_with(["/bin/pi", "--session", str(file.resolve())], self.root, {})

    def test_fixed_session_only(self):
        ref = self.create("gemini", "id-101")
        other = self.create("dsh", "id-102")
        for bad in [dict(ref, session_id=other["session_id"]), self.create("aider"),
                    self.create("gemini", "latest"), self.create("dsh", "1"), self.create("claude"),
                    dict(ref, source_agent="pi")]:
            with self.assertRaises(ValueError):
                native.open_native(self.engine, self.store, bad)
        self.launch.assert_not_called()
        self.web.assert_not_called()
        for data, expected in [(ref, ["gemini", "--resume", "id-101"]),
                               (self.create("opencode", "ses_abc"), ["opencode", "--session", "ses_abc"]),
                               (self.create("codex", "id-1"), ["codex", "resume", "id-1"])]:
            native.open_native(self.engine, self.store, dict(data, runtime="other", command="bad"))
            self.launch.assert_called_with(["/bin/" + expected[0], *expected[1:]], self.root, {})

    def test_antigravity_opens_only_bound_conversation_after_restart_and_handoff(self):
        sid = "4afc1284-52f2-47b7-8aca-97cf361d6985"
        ref = self.create("antigravity", sid, model="")
        with patch.object(adapters, "resolve_runtime_bin", return_value="/cli/agy") as resolve:
            for handoff in (False, True):
                if handoff:
                    self.engine.report(ref["task_id"], True, "done")
                    self.engine.switch_runtime(ref["task_id"], "claude", "handoff")
                restored = engine.Engine(store=self.store)
                result = native.open_native(restored, self.store, dict(ref, native_id="latest", prompt="bad"))
                self.assertEqual(result, {"runtime": "antigravity"})
                resolve.assert_called_with("antigravity")
                self.launch.assert_called_with(["/cli/agy", "--resume", sid], self.root, {})
                self.assertEqual(len(restored.snapshot()), 1)

    def test_antigravity_never_guesses_or_searches_personal_history(self):
        for sid in ("", "latest", "123", "4afc1284", "session-123", "4afc128452f247b78aca97cf361d6985"):
            with self.subTest(sid=sid), self.assertRaises(ValueError):
                native.open_native(self.engine, self.store, self.create("antigravity", sid))
        with patch.object(native.agent_sessions, "find_session_file") as scan:
            with self.assertRaises(native.agent_sessions.SessionUnavailable):
                native.agent_sessions.native_source("4afc1284-52f2-47b7-8aca-97cf361d6985", "antigravity")
            scan.assert_not_called()
        self.launch.assert_not_called()
        self.web.assert_not_called()

    def test_scoped_sessions_do_not_require_active_provider(self):
        pid = "fa-1122334455667788"
        model = "org/test"
        for rt, var in (("codex", "CODEX_HOME"), ("claude", "CLAUDE_CONFIG_DIR"),
                        ("gemini", "HOME"), ("opencode", None)):
            with self.subTest(runtime=rt):
                sid = "session-" + rt
                ref = self.create(rt, sid, model=model, dispatch={"binding": {"id": pid}})
                root = runtime_protocols.session_root(self.root, rt, pid, model)
                if var:
                    root.mkdir(parents=True)
                native.open_native(engine.Engine(store=self.store), self.store, ref)
                args, cwd, env = self.launch.call_args.args
                self.assertEqual(cwd, self.root)
                self.assertIn(sid, args)
                self.assertNotIn("untrusted message", str((args, env)))
                if var:
                    self.assertEqual(Path(env[var]), root)
                    self.assertIn(model, args)
                else:
                    providers = json.loads(env["OPENCODE_CONFIG_CONTENT"])["provider"]
                    self.assertIn(model, providers[pid]["models"])
                self.assertIn("127.0.0.1:0", str((args, env)))

    def test_gemini_viewer_does_not_enable_updates_or_grant_trust(self):
        pid = "fa-0123456789abcdef"
        root = runtime_protocols.session_root(self.root, "gemini", pid, "org/model")
        root.mkdir(parents=True)
        ref = self.create("gemini", "session-old", model="org/model", dispatch={"binding": {"id": pid}})
        native.open_native(self.engine, self.store, ref)
        args, _, env = self.launch.call_args.args
        self.assertNotIn("GEMINI_CLI_TRUST_WORKSPACE", env)
        self.assertNotIn("--skip-trust", args)
        self.assertEqual(Path(env["npm_config_prefix"]), root / "npm")
        settings = root / ".gemini/settings.json"
        data = json.loads(settings.read_text())
        self.assertFalse(data["general"]["enableAutoUpdate"])
        self.assertEqual(data["security"]["auth"]["selectedType"], "gemini-api-key")
        settings.write_text('{"custom": true}')
        native.open_native(self.engine, self.store, ref)
        self.assertEqual(json.loads(settings.read_text()), {"custom": True})

    def test_aider_tasks_in_shared_workspace_keep_distinct_history(self):
        adapter = adapters.PiAdapter(timeout=4)
        self.addCleanup(adapter.shutdown)
        cli = self.root / "aider-cli"
        cli.write_text('#!/bin/sh\ntest "$1" = --chat-history-file || exit 1\n'
                       'echo "$FA_TASK_RUNTIME" >> "$2"\necho OK\n')
        cli.chmod(0o700)
        self.enterContext(patch.object(adapters, "resolve_runtime_bin", return_value=str(cli)))
        self.enterContext(patch.multiple(server, _engine=self.engine, _state_store=self.store,
                          _active_timers={}, _latest_timing={},
                          _events=[], _event_seq=0, _live_output={}, _router_llm=None,
                          _adapter=adapter, _effects=Mock(), _runtime_cooldown={}))
        self.enterContext(patch.object(server, "handle_worker_report"))
        refs = [self.create("aider") for _ in range(2)]
        files = []
        for ref in refs:
            server.run_task_rounds(ref["task_id"])
            task = self.engine.get(ref["task_id"])
            self.assertEqual(task.state, "completed", task.error)
            restored = engine.Engine(store=self.store)
            native.open_native(restored, self.store, ref)
            args, _, _ = self.launch.call_args.args
            path = runtime_protocols.aider_history(self.root, ref["session_id"])
            self.assertIn(str(path), args)
            self.assertEqual(path.read_text().strip(), "aider")
            files.append(path)
        self.assertNotEqual(*files)
        files[0].unlink()
        files[0].symlink_to(files[1])
        with self.assertRaises(ValueError):
            native.open_native(restored, self.store, refs[0])
        self.assertEqual(self.launch.call_count, 2)

    def test_protected_post(self):
        request = Mock(path="/api/open-native-session")
        request._prompt_token_ok.return_value = False
        with patch.object(native, "open_native") as op:
            server.Handler.do_POST(request)
            self.assertEqual(request._json.call_args.args[1], 403)
            op.assert_not_called()

    def test_source_must_be_part_of_report(self):
        ref = self.create("fa")
        item = dict(agent="codex", session_id="found-id", url="/session/codex/found-id")
        self.engine.report(ref["task_id"], True, "report", sources=[item])
        with patch.object(native.agent_sessions, "native_source", return_value=dict(
                runtime="codex", native_id="found-id", workspace=str(self.root))) as get:
            native.open_native(self.engine, self.store, dict(ref, source_agent="codex", session_id="found-id"))
            get.assert_called_once_with("found-id", "codex")
            self.launch.assert_called_once_with(["/bin/codex", "resume", "found-id"], self.root, {})
