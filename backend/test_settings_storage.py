"""Exercise failed local writes without consulting any real provider."""
from datetime import datetime
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from automations import AutomationManager
from git_source import GitTriggerSource
from local_inbox_source import LocalInboxSource
import server


class SettingsStorageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.auto = AutomationManager(path=self.root / "jobs.json")
        self.git = GitTriggerSource(state_path=self.root / "git.json")
        self.jm = LocalInboxSource(state_path=self.root / "jm.json", dsh_db_path=self.root / "missing.sqlite")
        self.enterContext(patch.multiple(server, _automations=self.auto, _git_source=self.git, _local_inbox_source=self.jm))
        self.enterContext(patch("git_source._find_cli", return_value=""))
        self.job = dict(name="日报", prompt="只读摘要", cron="* * * * *")

    def post(self, path, **fields):
        raw = json.dumps(fields).encode()
        handler = Mock(path="/api/" + path, headers={"Content-Length": str(len(raw))}, rfile=io.BytesIO(raw))
        server.Handler.do_POST(handler)
        handler._json.assert_called_once()
        return handler._json.call_args.args

    def test_storage_failure_leaves_previous_configuration_and_no_partial_files(self):
        original = self.auto.upsert(self.job)
        self.jm.update_config({"enabled": False})
        self.git.update_config("github", {"enabled": False, "repos": ["demo/repo"]})
        self.assertEqual((self.root / "git.json").stat().st_mode & 0o777, 0o600)
        files = {p.name: p.read_bytes() for p in self.root.iterdir()}
        with patch.object(Path, "replace", side_effect=OSError("private-path")):
            for route, body in [
                ("local_inbox/config", {"enabled": True}),
                ("triggers/github", {"enabled": True, "repos": ["other/repo"]}),
                ("triggers/enterprise-git", {"enabled": True}),
                ("automations", self.job),
                ("automations/" + original["id"] + "/toggle", {"enabled": False}),
                ("automations/" + original["id"] + "/delete", {}),
            ]:
                data, code = self.post(route, **body)
                self.assertEqual(code, 503)
                self.assertFalse(data["ok"])
                self.assertNotIn("private-path", str(data))
            dispatch = Mock()
            with self.assertRaises(OSError):
                self.auto.tick(dispatch, now=datetime(2026, 12, 3, 10))
            dispatch.assert_not_called()
        self.assertEqual(self.auto.list(), [original])
        self.assertFalse(self.jm.get_config()["enabled"])
        self.assertFalse(self.git.get_config("github")["enabled"])
        self.assertEqual(self.git.get_config("github")["repos"], ["demo/repo"])
        self.assertFalse(self.git.get_config("enterprise_git")["enabled"])
        self.assertEqual(files, {p.name: p.read_bytes() for p in self.root.iterdir()})

    def test_filters_apply_to_cache_and_preserve_history(self):
        self.git._state["cached_candidates"] = [
            dict(id="gh-1", source="github", status="pending", kind="PR", title="doc"),
            dict(id="gh-2", source="github", status="pending", kind="Issue", title="question"),
            dict(id="gh-3", source="github", status="pending", kind="Issue", title="CI failed"),
            dict(id="gh-4", source="github", status="ignored", kind="Issue", title="read"),
            dict(id="eg-5", source="enterprise_git", status="pending", kind="MR", title="doc"),
        ]
        for selection, expected in [("reviewRequests", "gh-1"), ("mentions", "gh-2"), ("ciFailures", "gh-3")]:
            self.git.update_config("github", {"events": {
                key: key == selection for key in ("reviewRequests", "mentions", "ciFailures")
            }})
            self.assertEqual({c["id"] for c in self.git.list_candidates()}, {expected, "gh-4", "eg-5"})
        self.assertEqual(len(self.git._state["cached_candidates"]), 5)

    def test_failed_sync_preserves_previous_candidates(self):
        self.git.update_config("github", {"enabled": True, "repos": ["demo/repo"]})
        with patch.object(self.git, "_gh_api_get", return_value=[{"number": 1, "title": "example"}]):
            self.assertTrue(self.git.sync(source="github")["synced"])
        with patch.object(self.git, "_gh_api_get", side_effect=OSError("private")):
            data, status = self.post("triggers/sync", source="github")
        self.assertEqual(status, 503)
        self.assertFalse(data["ok"])
        self.assertNotIn("private", self.git.get_config("github")["lastError"])
        self.assertEqual([c["title"] for c in self.git.list_candidates()], ["example"])

    def test_launched_task_is_not_reported_as_failed_or_duplicated(self):
        self.git._state["cached_candidates"] = [
            dict(id="gh-42", source="github", kind="PR", title="doc", status="pending")
        ]
        job = self.auto.upsert(self.job)
        with (patch.object(Path, "replace", side_effect=OSError()),
              patch.object(server, "_source_runtime", return_value="pi"),
              patch.object(server, "_dispatch_source", return_value=Mock(id="t-42")) as dispatch):
            first = server.handle_execute_git_candidate("gh-42")
            self.assertTrue(first["ok"])
            self.assertTrue(first["warning"])
            second = server.handle_execute_git_candidate("gh-42")
            self.assertEqual(second["action"], "existing")
            self.assertEqual(second["task_id"], "t-42")
            dispatch.assert_called_once()
            result, = self.post("automations/" + job["id"] + "/run")
            self.assertTrue(result["ok"])
            self.assertTrue(result["warning"])
