"""Synthetic import and lookup tests. Set FA_TEST_MEMEX_BIN for the real CLI check."""
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import preview_index as index
import preview_search as search
import preview_sources as sources


class PreviewSearchTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), FA_OUT_DIR=str(self.home / "out")))
        self.enterContext(patch.object(search, "_BASE", self.home / "private"))
        self.addCleanup(search._load.cache_clear)

    def write(self, name, *rows):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return path

    def fixture(self):
        self.write(".codex/sessions/rollout-abc.jsonl",
                   dict(type="session_meta", payload=dict(id="abc")),
                   dict(type="response_item", payload=dict(type="message", role="user", content="测试页图标")),
                   dict(type="response_item", payload=dict(type="message", role="assistant", content="推荐位已显示")),
                   dict(type="response_item", payload=dict(type="message", role="tool", content="隐藏工具消息")),
                   dict(type="response_item", payload=dict(type="message", role="user", content="password=fixture")))
        self.write(".claude/projects/example/xyz.jsonl",
                   dict(type="user", sessionId="xyz", message=dict(content="灯光变化")))
        self.write(".pi/agent/sessions/fixtures/a.jsonl", dict(type="session", id="pi-fixture"),
                   dict(type="message", message=dict(role="user", content="形状设计")))
        self.write(".dsh/sessions/test/dsh-fixture/log.jsonl", dict(id="dsh-fixture"),
                   dict(type="user/message", data=dict(source=dict(kind="user"), content="文档检索")))

    def test_collect_only_visible_native_turns(self):
        self.fixture()
        rows = index._collect()
        self.assertEqual(set(rows), {("codex", "abc"), ("pi", "pi-fixture"),
                                     ("claude_code", "xyz"), ("dsh", "dsh-fixture")})
        self.assertEqual({text for _, _, text in rows["codex", "abc"]}, {"测试页图标", "推荐位已显示"})
        self.assertFalse(sources.clean("demo@example.test"))
        self.assertFalse(sources.clean("附件 /tmp/fixture.txt"))

    def test_skips_aliases_and_child_sessions(self):
        target = self.write("temp/sample.jsonl", dict(type="user", sessionId="sample", message=dict(content="别名")))
        branch = self.write(".claude/projects/example/subagents/agent-child.jsonl",
                            dict(type="user", sessionId="child", message=dict(content="重复")))
        (branch.parent.parent / "sample.jsonl").symlink_to(target)
        self.assertEqual(index._collect(), {})

    def test_projection_contains_no_prompt_or_source_id(self):
        self.fixture()
        salt, library = index._prepare(self.home, index._collect())
        self.assertEqual(len(library), 4)
        docs = list((self.home / ".claude/projects/codex").glob("*.jsonl"))
        self.assertEqual(len(docs), 1)
        content = [json.loads(line) for line in docs[0].read_text().splitlines()]
        self.assertTrue(all(row["sessionId"] != "abc" for row in content))
        self.assertTrue(all("推荐位" not in row["message"]["content"] for row in content))
        self.assertIn(search._encode(search._terms("推荐位已显示"), salt),
                      [row["message"]["content"] for row in content])

    def test_two_parallel_queries_dedupe_and_cap(self):
        barrier = threading.Barrier(2, timeout=1)
        def lookup(snapshot, tokens, deadline):
            barrier.wait()
            numbers = (1, 5, 6) if tokens == search._terms("推荐位") else (1, 2, 3, 4)
            return [dict(agent="pi", session_id=str(i), title="首页推荐位", snippet="", updated_at=i)
                    for i in numbers]
        with patch.object(search, "_snapshot", return_value=True), \
             patch.object(search, "_lookup", side_effect=lookup), \
             patch.object(search, "_keywords", return_value="推荐位"), \
             patch.object(search.agent_sessions, "search_sessions") as native:
            result = search.search("推荐位缓存刷新", 8)
        self.assertEqual(result["engine"], "memex")
        self.assertEqual([c["session_id"] for c in result["candidates"]], ["1","2","3","5","6"])
        native.assert_not_called()

    def test_fallback_with_no_index_and_no_secrets(self):
        results = {"sessions":[dict(agent="pi", session_id="example", title="示例报告",
                                    snippet="token=fixture", updated_at=5, cwd="/tmp/private")]}
        with patch.object(search.agent_sessions, "search_sessions", return_value=results) as native:
            self.assertEqual(search.search("继续")["engine"], "skipped")
            self.assertEqual(search.search("password=example")["engine"], "skipped")
            native.assert_not_called()
            result = search.search("示例报告")
        self.assertEqual(result["engine"], "native")
        self.assertEqual(result["candidates"][0]["snippet"], "")
        self.assertNotIn("cwd", result["candidates"][0])

    def test_invalid_executable_and_existing_generation_are_refused(self):
        source = self.write("bin/wrong", {})
        with self.assertRaises(ValueError):
            index.build(source)
        pointer = search._BASE / "CURRENT"
        self.assertFalse(pointer.exists())
        pointer.write_text("untouched")
        with patch.object(index, "_install") as install, self.assertRaises(ValueError):
            index.build(source)
        install.assert_not_called()
        self.assertEqual(pointer.read_text(), "untouched")

    def test_failed_index_is_not_published(self):
        self.fixture()
        with patch.object(index, "_install", return_value=Path("/tmp/memex")), \
             patch.object(index.subprocess, "run", side_effect=subprocess.TimeoutExpired([], 1)), \
             self.assertRaises(subprocess.TimeoutExpired):
            index.build(Path("/unused"))
        self.assertFalse((search._BASE / "CURRENT").exists())
        self.assertEqual(list(search._BASE.glob("gen-*")), [])

    @unittest.skipUnless(sys.platform == "darwin" and os.environ.get("FA_TEST_MEMEX_BIN"),
                         "optional pinned Memex executable")
    def test_real_memex_first_build_and_lookup(self):
        self.fixture()
        self.assertEqual(index.build(Path(os.environ["FA_TEST_MEMEX_BIN"])), 4)
        self.assertEqual(search._BASE.stat().st_mode & 0o077, 0)
        with patch.object(search.agent_sessions, "search_sessions") as native:
            for word, agent in (("推荐位", "codex"), ("灯光", "claude_code"), ("形状", "pi"), ("检索", "dsh")):
                answer = search.search(word)
                self.assertEqual(answer["engine"], "memex")
                self.assertEqual(answer["candidates"][0]["agent"], agent)
                self.assertIn(word, answer["candidates"][0]["snippet"])
            native.assert_not_called()


if __name__ == "__main__":
    unittest.main()
