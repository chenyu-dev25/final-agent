from __future__ import annotations

import datetime as _dt
import tempfile
import unittest
from pathlib import Path

import automations


class AutomationsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.mgr = automations.AutomationManager(path=Path(self._tmp.name) / "autos.json")

    def test_cron_matching(self) -> None:
        # 2026-12-08 is a Tuesday (dow=2)
        tue_10 = _dt.datetime(2026, 12, 8, 10, 0)
        self.assertTrue(automations.cron_matches("0 10 * * 2,5", tue_10))
        self.assertFalse(automations.cron_matches("0 9 * * 2,5", tue_10))
        self.assertTrue(automations.cron_matches("*/15 * * * *", _dt.datetime(2026, 12, 8, 10, 30)))

    def test_crud_and_tick_dedup(self) -> None:
        item = self.mgr.upsert({
            "name": "Pharmacy Agent 周二五巡检",
            "cron": "0 10 * * 2,5",
            "prompt": "查看近3天 git log 并总结改动",
            "runtime": "codex",
        })
        self.assertEqual(len(self.mgr.list()), 1)

        fired = []
        tue_10 = _dt.datetime(2026, 12, 8, 10, 0)
        ids1 = self.mgr.tick(lambda x: (fired.append(x["id"]) or "task-99"), now=tue_10)
        ids2 = self.mgr.tick(lambda x: (fired.append(x["id"]) or "task-100"), now=tue_10)
        self.assertEqual(ids1, [item["id"]])
        self.assertEqual(ids2, [])  # must not double-fire within same minute
        self.assertEqual(self.mgr.get(item["id"])["lastTaskId"], "task-99")

        self.assertTrue(self.mgr.delete(item["id"]))
        self.assertEqual(len(self.mgr.list()), 0)


if __name__ == "__main__":
    unittest.main()
