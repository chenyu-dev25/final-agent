from __future__ import annotations

import datetime as _dt
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import automations


class SchedulerStartupTests(unittest.TestCase):
    def test_state_override_cannot_pick_up_desktop_schedules(self):
        import server
        import os
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for env, expected in [
                ({"FA_STATE_PATH":str(folder / "qa.db")}, folder / "qa.db.automations.json"),
                ({"FA_OUT_DIR":tmp}, folder / "state.sqlite3.automations.json"),
                ({"FA_OUT_DIR":tmp,"FA_AUTOMATIONS_PATH":str(folder / "own.json")}, folder / "own.json"),
                ({"FA_OUT_DIR":server.adapters.default_out_base()}, automations.DEFAULT_AUTOMATIONS_PATH),
                ({}, automations.DEFAULT_AUTOMATIONS_PATH),
            ]:
                with self.subTest(expected=expected), patch.dict(os.environ, dict(env, HOME=str(Path.home())), clear=True), \
                        patch.object(server, "_automations", None):
                    self.assertEqual(server._get_automations()._path, expected)

    def test_checks_current_minute_before_sleep_and_stops_without_inbox_work(self):
        import server
        with patch.object(server, "_shutting_down") as stop, patch.object(server, "_tick_inbox") as inbox, \
                patch.object(server, "_get_automations") as get:
            stop.is_set.side_effect = (False, True)
            stop.wait.return_value = True
            server._automation_loop()
            get.return_value.tick.assert_called_once_with(server._dispatch_automation_item)
            stop.wait.assert_called_once_with(30)
            inbox.assert_not_called()


class AutomationsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "autos.json"
        self.mgr = automations.AutomationManager(path=self.path)
        self.now = _dt.datetime(2026, 12, 8, 9, 0)

    def add(self, name):
        return self.mgr.upsert(dict(id=name, name=name, prompt="生成摘要", cron="* * * * *"))

    def test_cron_matching(self) -> None:
        # 2026-12-08 is a Tuesday (dow=2)
        tue_10 = _dt.datetime(2026, 12, 8, 10, 0)
        self.assertTrue(automations.cron_matches("0 10 * * 2,5", tue_10))
        self.assertFalse(automations.cron_matches("0 9 * * 2,5", tue_10))
        self.assertTrue(automations.cron_matches("*/15 * * * *", _dt.datetime(2026, 12, 8, 10, 30)))

    def test_invalid_rules_do_not_replace_or_fire(self):
        job = self.add("daily")
        for rule in ("*/0 * * * *", "*/-2 * * * *", "* 24 * * *", "* * * * 0-8",
                     "0,abc * * * *", "0,,30 * * * *", "* * 0 * *", "* * * 3-1 *"):
            with self.subTest(rule=rule):
                with self.assertRaises(ValueError):
                    self.mgr.upsert(dict(job, cron=rule))
                self.assertFalse(automations.cron_matches(rule, self.now))
        self.assertEqual(self.mgr.list(), [job])

    def test_sunday_ranges_preserve_step_and_both_aliases(self):
        sunday = _dt.datetime(2026, 12, 13, 9, 0)
        for dow in ("0", "7", "6-7", "1-7/2"):
            self.assertTrue(automations.cron_matches(f"0 9 * * {dow}", sunday))
        self.assertFalse(automations.cron_matches("0 9 * * 2-7/2", sunday))

    def test_pending_jobs_rechecked_after_other_dispatch(self):
        for job in ("paused", "deleted", "changed", "first"):
            self.add(job)
        other = automations.AutomationManager(path=self.path)

        def dispatch(item):
            if item["id"] == "first":
                other.toggle("paused", False)
                other.delete("deleted")
                other.upsert(dict(other.get("changed"), cron="0 10 * * *"))
            return "task-" + item["id"]

        self.assertEqual(self.mgr.tick(dispatch, now=self.now), ["first"])
        self.assertFalse(self.mgr.get("paused")["enabled"])
        self.assertIsNone(self.mgr.get("deleted"))
        self.assertEqual(self.mgr.tick(lambda _: "task-next", now=self.now.replace(hour=10)),
                         ["first", "changed"])

    def test_competing_schedulers_only_one_dispatch_and_no_lock_in_callback(self):
        self.add("daily")
        other = automations.AutomationManager(path=self.path)
        start, finish = threading.Event(), threading.Event()

        def dispatch(_):
            start.set()
            finish.wait(timeout=5)
            return "task-first"

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.mgr.tick, dispatch, now=self.now)
            try:
                self.assertTrue(start.wait(timeout=3))
                second = pool.submit(other.tick, lambda _: "duplicate", now=self.now)
                self.assertEqual(second.result(timeout=2), [])
            finally:
                finish.set()
            self.assertEqual(first.result(timeout=2), ["daily"])
        self.assertEqual(other.get("daily")["lastTaskId"], "task-first")

    def test_restart_skips_inflight_but_can_dispatch_unclaimed_job(self):
        self.add("waiting")
        self.add("inflight")

        class InterruptedDispatch(BaseException):
            pass

        def interrupted(_):
            raise InterruptedDispatch

        with self.assertRaises(InterruptedDispatch):
            self.mgr.tick(interrupted, now=self.now)
        restarted = automations.AutomationManager(path=self.path)
        self.assertTrue(restarted.get("inflight")["lastError"])
        self.assertEqual(restarted.tick(lambda _: "task-waiting", now=self.now), ["waiting"])
        self.assertEqual(restarted.tick(lambda _: "duplicate", now=self.now), [])

    def test_failed_receipt_write_does_not_repeat_or_reserve_following_jobs(self):
        self.add("waiting")
        self.add("sent")
        save = automations.write_settings

        def write(path, rows):
            if any(row["lastTaskId"] for row in rows):
                raise OSError("disk full")
            save(path, rows)

        with patch.object(automations, "write_settings", side_effect=write), self.assertRaises(OSError):
            self.mgr.tick(lambda _: "task-sent", now=self.now)
        restarted = automations.AutomationManager(path=self.path)
        self.assertTrue(restarted.get("sent")["lastError"])
        self.assertEqual(restarted.tick(lambda _: "task-waiting", now=self.now), ["waiting"])

    def test_old_result_cannot_replace_newer_attempt(self):
        self.add("every-minute")
        later = self.now + _dt.timedelta(minutes=1)

        def dispatch(_):
            self.mgr.tick(lambda _: "newer", now=later)
            return "older"

        self.mgr.tick(dispatch, now=self.now)
        self.assertEqual(self.mgr.get("every-minute")["lastTaskId"], "newer")
        self.assertEqual(self.mgr.tick(lambda _: "replayed", now=self.now), [])

    def test_unreadable_config_never_runs_stale_work_or_gets_overwritten(self):
        self.add("daily")
        self.path.write_bytes(b"[")
        with self.assertRaises(OSError):
            self.add("new")
        self.assertEqual(self.path.read_bytes(), b"[")
        self.assertEqual(self.mgr.tick(lambda _: "stale", now=self.now), [])

    def test_paused_job_stays_paused_on_edit_and_malformed_boolean(self):
        job = self.add("paused")
        self.mgr.toggle("paused", False)
        self.mgr.upsert(dict(id="paused", name="edit", prompt="改用三行摘要"))
        with self.assertRaises(ValueError):
            self.mgr.upsert(dict(job, enabled="false"))
        self.assertIsNone(self.mgr.toggle("paused", "false"))
        self.assertFalse(self.mgr.get("paused")["enabled"])
        self.assertEqual(self.mgr.tick(lambda _: "oops", now=self.now), [])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_failed_and_uncertain_launches_wait_for_next_minute(self):
        for name in ("ok", "unknown", "failed"):
            self.add(name)

        def dispatch(item):
            if item["id"] == "failed":
                raise RuntimeError("internal detail")
            return "" if item["id"] == "unknown" else "task-ok"

        self.assertEqual(self.mgr.tick(dispatch, now=self.now), ["ok"])
        self.assertNotIn("internal detail", str(self.mgr.list()))
        for name in ("failed", "unknown"):
            item = self.mgr.get(name)
            self.assertTrue(item["lastError"])
            self.assertFalse(item["lastRunAt"])
        self.assertEqual(self.mgr.tick(dispatch, now=self.now), [])
        self.assertEqual(self.mgr.tick(lambda _: "task-next", now=self.now.replace(minute=1)),
                         ["failed", "unknown", "ok"])
        self.assertTrue(all(not row["lastError"] for row in self.mgr.list()))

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
