"""One-time desktop import, isolated from real profiles, chat events and models."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import portrait_review
from portrait_runtime import PortraitRuntime
from portrait_service import DesktopArchive
from state_store import StateStore


class PortraitImportTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "trial" / "state.sqlite3"
        self.archive = DesktopArchive(root / "portrait.json", root / "original.sqlite3")
        self.archive.path.write_text(json.dumps({
            "name": "测试人", "focus": ["陶艺", "摄影"], "records": [
                {"title": "兴趣", "kind": "原话", "text": "我喜欢摄影。", "time": 1700000000,
                 "traits": [{"source": "me", "relation": "喜欢", "target": "摄影"}]},
                {"title": "爱好", "kind": "摘要", "text": "摄影与陶艺",
                 "traits": [{"source": "me", "relation": "喜欢", "target": "摄影"},
                            {"source": "me", "relation": "喜欢", "target": "陶艺"}]},
                {"title": "设备", "kind": "原话", "text": "摄影使用相机。",
                 "traits": [{"source": "摄影", "relation": "使用", "target": "相机"}]},
            ]}))
        self.open_store()
        self.addCleanup(lambda: self.store.close())

    def open_store(self):
        self.store = StateStore(self.path)
        self.db = self.store.portrait

    def runtime(self, desktop=True):
        runtime = PortraitRuntime(self.store, SimpleNamespace(configured=False),
                                  self.store.load_events(), lambda: None, archive=self.archive,
                                  local_path=self.path.with_name("portrait.json") if desktop else None)
        return self.enterContext(closing(runtime))

    def say(self, seq, text):
        event = {"seq": seq, "text": text, "kind": "user"}
        self.store.save_event(event)
        self.db.ingest([event])

    def test_database_restores_names_multihop_and_sources_without_files(self):
        original = self.archive.path.read_bytes()
        self.assertTrue(self.db.import_archive(self.archive))
        self.assertFalse(self.db.import_archive(self.archive))
        self.assertEqual(self.archive.path.read_bytes(), original)
        self.assertFalse(self.archive.state_path.exists())
        self.archive.path.unlink()
        self.store.close()
        self.open_store()

        self.assertFalse(self.store.load_events())
        self.assertFalse(self.store._db.execute("PRAGMA foreign_key_check").fetchall())
        self.assertEqual(len(self.db.graph(include_archive=True)["edges"]), 3)
        self.assertFalse(self.db.graph()["edges"])
        self.assertFalse(self.runtime(desktop=False).snapshot()["edges"])
        graph = self.runtime().snapshot()
        labels = {n["id"]: n["label"] for n in graph["nodes"]}
        self.assertEqual(labels["me"], "测试人")
        self.assertEqual([(labels[e["source"]], e["relation"], labels[e["target"]], e["sources"])
                          for e in graph["edges"]], [
            ("测试人", "喜欢", "陶艺", [-2]), ("测试人", "喜欢", "摄影", [-1, -2]),
            ("摄影", "使用", "相机", [-3])])
        self.assertEqual(set(graph["sources"]), {-1, -2, -3})
        self.assertEqual(graph["sources"][-1]["excerpt"], "我喜欢摄影。")
        self.assertEqual(graph["sources"][-1]["time"], 1700000000)
        self.assertEqual(graph["sources"][-2]["origin"], "摘要")
        self.assertIsNone(graph["sources"][-2]["time"])
        self.assertEqual(graph["curator"]["context"], "")

    def test_archive_only_review_restart_and_new_statement(self):
        self.db.import_archive(self.archive)
        rt = self.runtime()
        edge = next(e for e in rt.snapshot()["edges"] if e["sources"] == [-1, -2])
        rt.review(dict(edge, action="confirm"))
        rt.review(dict(edge, action="classify", facet="goals"))
        self.assertEqual(rt.context(), "")
        self.assertFalse(rt.reviews.exists())
        self.store.close()
        self.open_store()
        rt = self.runtime()
        saved = next(e for e in rt.snapshot()["edges"] if e["target"] == edge["target"])
        self.assertTrue(saved["confirmed"])
        self.assertEqual(saved["facet"], "goals")
        rt.review(dict(saved, action="remove"))
        self.assertFalse(self.db.import_archive(self.archive))
        self.assertEqual(set(self.runtime().snapshot()["sources"]), {-2})
        self.say(1, "我喜欢摄影")
        restored = self.runtime().snapshot()
        self.assertEqual({e["target"]: e["sources"] for e in restored["edges"]}[edge["target"]], [1])
        self.assertNotIn(-1, restored["sources"])

    def test_existing_live_review_and_withdrawal_take_precedence(self):
        self.say(1, "我喜欢摄影")
        self.say(2, "我不再喜欢陶艺了")
        self.db.review(dict(self.db.graph()["edges"][0], action="classify", facet="goals"))
        live = self.db.graph()
        self.db.import_archive(self.archive)
        self.assertEqual(self.db.graph(), live)
        self.assertEqual(len(self.store.load_events()), 2)
        rt = self.runtime()
        graph = rt.snapshot()
        self.assertNotIn("陶艺", [n["label"] for n in graph["nodes"]])
        edge, = [e for e in graph["edges"] if e["source"] == "me"]
        self.assertEqual(edge["sources"], [1, -1, -2])
        self.assertEqual(edge["facet"], "goals")
        self.assertIn("摄影", rt.context())
        self.assertNotIn("相机", rt.context())
        rt.review(dict(edge, action="remove"))
        self.assertFalse(rt.snapshot()["edges"])

    def test_archive_confirmation_cannot_promote_a_later_model_guess(self):
        rt = self.runtime()
        # One approval in the legacy overlay and another in SQLite after import.
        old = next(e for e in rt.snapshot()["edges"] if e["sources"] == [-1, -2])
        rt.review(dict(old, action="confirm"))
        self.db.import_archive(self.archive, review_path=rt.reviews)
        edge = next(e for e in rt.snapshot()["edges"] if e["sources"] == [-2])
        rt.review(dict(edge, action="confirm"))
        self.say(1, "帮我看看活动安排")
        self.db.apply([dict(source="me", relation="喜欢", target=target, action="upsert",
                            basis="tentative", confidence=.4, facet="interests", sources=[1])
                       for target in ("陶艺", "摄影")])
        live = self.db.graph()["edges"]
        self.assertEqual(len(live), 2)
        for e in live:
            self.assertEqual(e["sources"], [1])
            self.assertFalse(e.get("confirmed"))
        self.assertEqual(self.runtime().context(), "")

    def test_preimport_reviews_are_respected_after_files_disappear(self):
        rt = self.runtime()
        edge = next(e for e in rt.snapshot()["edges"] if e["sources"] == [-2])
        portrait_review.review(rt.reviews, dict(edge, action="remove"), rt.snapshot)
        self.db.import_archive(self.archive, review_path=rt.reviews)
        # Changes to either legacy file after import must not hide live database rows.
        other = next(e for e in rt.snapshot()["edges"] if e["sources"] == [-1, -2])
        source_review = self.archive.path.with_name("portrait-reviews.json")
        for path in (source_review, rt.reviews):
            portrait_review.review(path, dict(other, action="remove"), rt.snapshot)
            self.assertEqual(len(self.runtime().snapshot()["edges"]), 2)
        source_review.unlink()
        rt.reviews.unlink()
        self.archive.path.unlink()
        graph = self.runtime().snapshot()
        self.assertEqual({n["label"] for n in graph["nodes"]}, {"测试人", "摄影", "相机"})

    def test_bad_json_and_interrupted_write_leave_import_retryable(self):
        original = self.archive.path.read_bytes()
        self.archive.path.write_text("{")
        with self.assertRaises(ValueError):
            self.db.import_archive(self.archive)
        self.archive.path.write_bytes(original)
        conn = self.store._db
        conn.execute("""CREATE TRIGGER interrupt_import BEFORE INSERT ON memory_relations
            WHEN (SELECT count(*) FROM memory_relations) = 1
            BEGIN SELECT raise(ABORT, 'fixture'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.import_archive(self.archive)
        self.assertEqual(conn.execute("SELECT count(*) FROM memory_entities").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT count(*) FROM memory_relations").fetchone()[0], 0)
        conn.execute("DROP TRIGGER interrupt_import")
        self.assertTrue(self.db.import_archive(self.archive))
        self.assertEqual(len(self.db.graph(include_archive=True)["edges"]), 3)
