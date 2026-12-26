"""Unit tests for task archiving and stream clear."""
import unittest
from engine import Engine, COMPLETED, RUNNING


class TestArchiveAndClear(unittest.TestCase):
    def test_single_archive_and_unarchive_and_append(self):
        eng = Engine()
        t = eng.create("翻译文档")
        self.assertFalse(t.archived)
        self.assertFalse(t.view()["archived"])

        eng.set_archived(t.id, True)
        self.assertTrue(eng.get(t.id).archived)
        self.assertTrue(eng.get(t.id).view()["archived"])

        eng.set_archived(t.id, False)
        self.assertFalse(eng.get(t.id).archived)

        # Appending to an archived task automatically unarchives it
        eng.report(t.id, True, "done")
        eng.set_archived(t.id, True)
        eng.append(t.id, "再补一段英文总结")
        self.assertFalse(eng.get(t.id).archived)

    def test_archive_completed_only_archives_terminal_tasks(self):
        eng = Engine()
        t1 = eng.create("已完成任务")
        eng.report(t1.id, True, "ok")
        t2 = eng.create("运行中任务")
        # t2 stays QUEUED/RUNNING
        t3 = eng.create("失败任务")
        eng.report(t3.id, False, "boom")

        ids = eng.archive_completed()
        self.assertEqual(set(ids), {t1.id, t3.id})
        self.assertTrue(eng.get(t1.id).archived)
        self.assertFalse(eng.get(t2.id).archived)
        self.assertTrue(eng.get(t3.id).archived)
        # Calling again returns empty list
        self.assertEqual(eng.archive_completed(), [])


if __name__ == "__main__":
    unittest.main()
