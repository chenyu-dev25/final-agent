"""Exercise the portrait ledger only in fresh per-test SQLite databases."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from portrait_review import InvalidReview
from state_store import StateStore


def claim(*seqs, **fields):
    defaults = dict(source="me", relation="习惯", target="先看原型", facet="habits", scope="产品设计",
                    basis="observed", confidence=.85, sources=list(seqs), action="upsert")
    return {**defaults, **fields}


class PortraitStoreTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "state.sqlite3"
        self.open_store()
        self.addCleanup(lambda: self.store.close())

    def open_store(self):
        self.store = StateStore(self.path)
        self.db = self.store.portrait

    def event(self, seq, text, **fields):
        event = {"kind": "user", "seq": seq, "text": text, **fields}
        self.store.save_event(event)
        return event

    def test_migrate_existing_events_without_rewriting_payload(self):
        self.store.close()
        self.path = self.path.with_name("legacy.sqlite3")
        old = sqlite3.connect(self.path)
        payload = json.dumps({"seq": 5, "kind": "user", "text": "我喜欢摄影"})
        with old:
            old.execute("CREATE TABLE events(seq INTEGER PRIMARY KEY,payload TEXT NOT NULL)")
            old.execute("INSERT INTO events VALUES(5,?)", (payload,))
        old.close()
        self.open_store()
        self.assertEqual(self.db.ingest(self.store.load_events()), 1)
        self.assertEqual(self.db.graph()["edges"][0]["sources"], [5])
        self.assertEqual(self.store._db.execute("SELECT payload FROM events").fetchone()[0], payload)

    def test_backfill_multihop_restart_and_metadata(self):
        events = [self.event(1, "我的朋友小周喜欢摄影"), self.event(2, "我喜欢摄影"),
                  self.event(3, "我喜欢游泳", request_id="req-local_inbox-auto"),
                  self.event(4, "我喜欢网球", kind="router"),
                  self.event(5, "我喜欢旅行", portrait_traits=[])]
        self.assertEqual(self.db.ingest(events[::-1]), 3)
        self.assertEqual(self.db.ingest(events), 0)
        graph = self.db.graph()
        self.assertEqual(len(graph["edges"]), 3)
        self.assertEqual({n["label"]: n["sources"] for n in graph["nodes"]},
                         {"我": [2, 1], "小周": [1], "摄影": [2, 1]})
        self.assertEqual(self.db.get_meta("rules", {}), {})
        settings = {"revision": 3, "rules": "测试", "enabled": False}
        self.db.set_meta("rules", settings)
        self.store.close()
        self.open_store()
        self.assertEqual(self.db.get_meta("rules"), settings)
        self.assertEqual(self.db.ingest(self.store.load_events()), 0)
        self.assertEqual(self.db.graph(), graph)
        self.assertEqual(self.store.load_events(), events)
        self.assertEqual(self.store._db.execute("SELECT count(*) FROM memory_dimensions").fetchone()[0], 6)
        self.assertFalse(self.store._db.execute("PRAGMA foreign_key_check").fetchall())

    def test_rule_negative_suppresses_import_even_when_absent(self):
        first = self.event(1, "我不再喜欢摄影了")
        self.db.ingest([first])
        self.assertFalse(self.db.graph()["edges"])
        removed = self.db.graph()["suppressed"][0]
        self.db.ingest([self.event(2, "我喜欢摄影")])
        graph = self.db.graph()
        self.assertEqual(graph["suppressed"], [removed])
        self.assertEqual(graph["edges"][0]["sources"], [2])
        self.assertEqual(removed, {k: graph["edges"][0][k] for k in removed})

    def test_review_preserves_manual_decisions_and_forget_prevents_replay(self):
        for i in range(1, 5):
            self.event(i, "能不能先看看方案")
        self.assertEqual(self.db.apply([claim(1, 2, 1)]), 1)
        self.assertEqual(self.db.apply([claim(2, 1)]), 0)
        edge = self.db.graph()["edges"][0]
        self.assertEqual(edge["sources"], [2, 1])
        self.assertEqual(edge["scope"], "产品设计")
        self.assertEqual(edge["confidence"], .85)
        self.assertTrue(self.db.review(dict(edge, action="classify", facet="goals")))
        self.db.apply([claim(2, 3, basis="explicit")])
        self.assertEqual(self.db.graph()["edges"][0]["facet"], "goals")
        self.assertTrue(self.db.review(dict(edge, action="confirm")))
        self.db.apply([claim(4, basis="tentative", scope="别的场景"), claim(4, action="retract")])
        current = self.db.graph()["edges"][0]
        self.assertTrue(current["confirmed"])
        self.assertEqual(current["sources"], [3, 2, 1])
        self.assertEqual(current["scope"], "产品设计")
        self.assertEqual(current["basis"], "explicit")
        self.assertEqual(current["facet"], "goals")
        self.assertTrue(self.db.review(dict(edge, action="remove")))
        with self.assertRaises(InvalidReview):
            self.db.review(dict(edge, action="confirm"))
        self.assertEqual(self.db.apply([claim(1, 3, 4)]), 0)
        self.assertFalse(self.db.graph()["edges"])
        self.db.ingest([self.event(5, "我习惯先看原型")])
        revived = self.db.graph()["edges"][0]
        self.assertEqual(revived["sources"], [5])
        self.assertFalse(revived.get("confirmed"))
        self.assertEqual(revived["facet"], "habits")
        self.assertTrue(self.db.graph()["suppressed"])

    def test_literal_correction_can_withdraw_confirmed_model_claim(self):
        self.event(1, "看过原型再选")
        self.db.apply([claim(1, basis="tentative")])
        edge = self.db.graph()["edges"][0]
        self.db.review(dict(edge, action="confirm"))
        self.db.ingest([self.event(2, "我不再习惯先看原型了")])
        self.assertFalse(self.db.graph()["edges"])
        self.assertEqual(self.db.apply([claim(1, basis="explicit")]), 0)

    def test_transaction_replaces_prior_evidence_and_keeps_history(self):
        for i in range(1, 5):
            self.event(i, "沟通偏好")
        self.db.apply([claim(1, 2)])
        correction = [claim(3, action="retract", basis="explicit"), claim(3, target="先讨论方案")]
        self.assertEqual(self.db.apply(correction), 2)
        self.assertEqual(self.db.apply(correction), 0)
        self.assertEqual(self.db.apply([claim(2)]), 0)
        self.assertEqual([n["label"] for n in self.db.graph()["nodes"]], ["我", "先讨论方案"])
        history = self.store._db.execute("SELECT action,payload FROM memory_history ORDER BY id").fetchall()
        self.assertEqual([r[0] for r in history], ["upsert", "retract", "upsert"])
        self.assertEqual(json.loads(history[1][1])["sources"], [3])
        self.db.apply([claim(1, 2, 4)])
        self.assertEqual(self.db.graph()["edges"][0]["sources"], [4])

    def test_origin_checks_and_atomic_rollback(self):
        self.event(1, "测试")
        self.event(2, "机器人", kind="router")
        self.event(3, "定时任务", request_id="req-cron-1234")
        for invalid in (claim(2), claim(3), claim(99), claim(True), claim(1, confidence=float("nan")),
                        claim(1, source="同事"), claim(1, target="密码"), claim(1, scope="🤖"),
                        claim(1, facet="unknown"), claim(1, relation="不喜欢"), claim(1, confidence=True)):
            with self.assertRaises(ValueError):
                self.db.apply([claim(1), invalid])
        self.assertFalse(self.db.graph()["edges"])
        self.store._db.execute("""CREATE TRIGGER fail_second BEFORE INSERT ON memory_entities
            WHEN new.label='触发回滚' BEGIN SELECT raise(ABORT, 'fixture'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.apply([claim(1), claim(1, target="触发回滚")])
        self.assertFalse(self.db.graph()["edges"])
        self.assertFalse(self.store._db.execute("SELECT * FROM memory_history").fetchall())
