"""Authenticated local lookup is kept separate from workspace selection and cloud context."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from engine import Engine
import local_projects as projects
import server


class LocalProjects(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.docs = self.home / "Documents"
        self.repo = self.docs / "nested" / "other" / "Orchid-1.3"
        self.repo.mkdir(parents=True)
        (self.repo / "go.mod").touch()
        self.download = self.home / "Downloads"
        self.download.mkdir()
        self.archive = self.download / "Orchid-1.3.zip"
        self.archive.touch()
        self.index = self.enterContext(patch.object(projects, "_spotlight", return_value=[self.repo]))
        self.enterContext(patch.multiple(server, _engine=Engine(), _state_store=None, _event_seq=0,
                                         _portrait=None, _events=[], _prompt_token=b"app"))

    def test_scoped_queries(self):
        for text in ("电脑里有一个orchid，你找找，能找到吗", "Orchid项目在哪儿？", "帮我在本地找一下Orchid",
                     "我的电脑上有没有Orchid", "请查找本机的Orchid目录"):
            self.assertEqual(projects.subject(text).lower(), "orchid", text)
        self.assertEqual(projects.subject("电脑上「夜间 工具」项目在哪？"), "夜间 工具")
        for text in ("找个项目", "给我介绍Orchid项目", "电脑上找一下orchid，然后打开",
                     "帮我找Orchid项目", "找本机../org", '本机找一下"Or*"', "给我找本机的图片并发给他",
                     "别找本地orchid", "分析本机的 Orchid 源码", "在电脑上找a/b"):
            self.assertFalse(projects.subject(text), text)
        for name in ("a/*", '"x"', "a*", "bad\ninput", ".."):
            self.assertEqual(projects.locate(name, Mock()), [])
        self.index.assert_not_called()

    def test_dedupe_no_subpackage_hidden_link_stale_or_unrelated(self):
        private = self.docs / ".private/Orchid"
        module = self.repo / "orchid"
        wrong = self.docs / "orchid-cache"
        outside = self.home / "Orchid"
        for d in (private, module, wrong, outside):
            d.mkdir(parents=True)
        link = self.download / "orchid"
        link.symlink_to(outside)
        self.index.return_value += [private, module, wrong, outside, self.docs / "orchid", link, self.archive]
        self.assertEqual(projects.locate("ORCHID", server._discover_workspaces),
                         [("项目", self.repo), ("压缩包", self.archive)])

    def test_unindexed_project_and_top_level_archive(self):
        self.index.return_value = []
        project = self.docs / "work/Orchid"
        (project / ".git").mkdir(parents=True)
        hits = projects.locate("orchid", server._discover_workspaces)
        self.assertEqual(hits, [("项目", project), ("压缩包", self.archive)])
        self.assertEqual(projects.answer("orchid", hits, True), f"`{project}`")

    def send(self, text, rid):
        server._record_request(text, rid)
        server.handle_line(text, rid, allow_local_search=True)
        return server._events[-1]

    def test_follow_up_rechecks_candidates_and_handles_ambiguity(self):
        first = self.send("在电脑里找找orchid", "one")
        self.assertIn(str(self.archive), first["text"])
        second = self.download / "Orchid"
        (second / ".git").mkdir(parents=True)
        answer = self.send("把路径给我，我在编辑器里面打开", "two")
        self.assertIn(str(second), answer["text"])
        self.assertIn(str(self.repo), answer["text"])
        self.assertNotIn("zip", answer["text"])
        self.assertNotIn(str(self.home), str(server._router_context()))
        self.assertEqual(server._engine.snapshot(), [])
        self.repo.rename(self.repo.with_name("moved"))
        self.assertEqual(self.send("路径呢", "three")["text"], f"`{second}`")
        server.append_event("stream_clear", "")
        self.assertFalse(server._locate_project("给我路径", "four"))
        self.send("找本地orchid", "five")
        server._record_request("说说别的", "six")
        self.assertFalse(server._locate_project("给我路径", "seven"))

    def test_results_visible_only_in_desktop_feed(self):
        self.send("在本机找一下orchid", "one")
        handler = object.__new__(server.Handler)
        handler.path = "/api/events"
        for token in ("", "other", "app"):
            handler.headers = {"X-FA-Prompt-Token": token}
            with patch.object(handler, "_json") as reply:
                handler.do_GET()
                event = reply.call_args.args[0]["events"][-1]
                self.assertEqual(event["kind"], "router")
                self.assertNotIn("subject", event)
                self.assertEqual(str(self.repo) in event["text"], token == "app")
        self.assertEqual(server._events[-1]["kind"], "local_project")

    def test_other_channels_and_explicit_dispatch_do_not_search(self):
        with patch.object(server, "_dispatch_manual"), patch.object(server, "_continue_task"), \
                patch.object(server, "_router_llm", None), patch.object(server, "classify_with_squilla", return_value=None):
            for args in ({}, dict(task_hint="task-0001", runtime="pi", allow_local_search=True),
                         dict(runtime="codex", allow_local_search=True), dict(images=["img"], allow_local_search=True)):
                server.handle_line("电脑上找找orchid", "x", **args)
        self.index.assert_not_called()
