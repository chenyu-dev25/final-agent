"""Keyboard retrieval uses rendered FA rounds, without sending search text to a model."""
import json
import unittest

from playwright.sync_api import expect
import test_inbox_focus_ui as fixture


class QuickHistoryTests(unittest.TestCase):
    def setUp(self):
        self.page, self.errors, _, _ = fixture.InboxPreviewTests.open_inbox(
            self, lambda _: dict(candidates=[], counts={"pending": 0}, filteredCount=0), desktop=True)
        self.loc = self.page.locator
        self.tasks = []
        self.queue = []
        self.seq = 0
        self.page.route("**/api/events?*", self.poll)
        self.page.route("**/api/tasks.json", lambda r: r.fulfill(json={"tasks": self.tasks}))
        self.tasks.extend([
            dict(id="task-0001", text="整理春季活动方案", state="completed", runtime="codex", round=1,
                 request_ids=["r2"], result="图表已更新"),
            dict(id="task-0002", text="准备城市快闪店物料", state="completed", runtime="pi", round=0,
                 request_ids=["r3"], result="物料清单已确认"),
            dict(id="task-0003", text="上季度活动复盘", state="completed", runtime="codex",
                 round=0, archived=True, request_ids=["r4"], result="归档摘要")])
        self.turn(0, 0, "r1", "整理春季活动方案", "首站在杭州，下一站是宁波。",
                  [dict(name="spring.csv", size=120, kind="text", revision="r1")])
        self.turn(0, 1, "r2", "加上周六场次的图例", "图表已更新")
        self.turn(1, 0, "r3", "准备城市快闪店物料", "杭州站物料清单已确认")
        self.turn(2, 0, "r4", "上季度活动复盘", "归档摘要")
        self.page.reload()
        expect(self.loc(".router-delivery")).to_have_count(4)
        self.search = self.loc("#quick-search")
        self.rows = self.loc(".quick-task")
        self.editor = self.loc("#composer-box textarea")

    def poll(self, route):
        events, self.queue = self.queue, []
        route.fulfill(json={"events": events})

    def turn(self, n, rnd, rid, question, text, files=None):
        task = self.tasks[n]
        d = dict(task_id=task['id'], round=rnd, request_ids=[rid], artifacts=files or [],
                 execution=dict(runtime=task["runtime"]), text=text, ok=True)
        for kind, body in [("user", question), ("delivery", json.dumps(d))]:
            self.seq += 1
            self.queue.append(dict(seq=self.seq, kind=kind, text=body, task_id=task["id"], round=rnd,
                                   request_id=rid, runtime=task["runtime"]))

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def find(self, text):
        self.page.keyboard.press("Control+k")
        expect(self.search).to_be_focused()
        self.search.fill(text)

    def test_go_to_artifact_then_followup_after_clear(self):
        self.find("Spring.CSV")
        expect(self.rows).to_have_count(1)
        expect(self.rows.locator("mark")).to_have_text("spring.csv")
        self.search.press("Enter")
        expect(self.loc(".router-delivery.is-located")).to_have_attribute("data-round", "0")
        self.seq += 1
        self.queue.append(dict(kind="stream_clear", text="", seq=self.seq))
        expect(self.loc(".router-delivery")).to_have_count(0)
        self.find("周六场次")
        expect(self.rows).to_contain_text("第 2 轮")
        self.rows.click()
        expect(self.loc(".msg-user.is-located")).to_contain_text("周六场次")
        expect(self.loc("#task-focus-id")).to_have_text("task-0001")

    def test_keyboard_selection_survives_refresh_without_losing_draft(self):
        self.editor.fill("留在输入框")
        self.find("杭州")
        expect(self.rows).to_have_count(2)
        self.search.press("ArrowDown")
        chosen = self.rows.nth(1).get_attribute("data-id")
        self.tasks[1]["state"] = "failed"
        expect(self.rows.locator("small").filter(has_text="未完成")).to_be_visible()
        expect(self.loc('.quick-task[aria-selected="true"]')).to_have_attribute("data-id", chosen)
        self.search.press("Enter")
        expect(self.loc("#task-focus-id")).to_have_text(chosen)
        expect(self.editor).to_have_value("")
        self.loc("#task-focus-exit").click()
        expect(self.editor).to_have_value("留在输入框")

    def test_archived_and_no_match_and_ime(self):
        self.find("归档摘要")
        expect(self.rows).to_have_count(1)
        self.search.dispatch_event("keydown", {"key":"Enter", "isComposing":True})
        expect(self.search).to_be_visible()
        self.search.fill("不存在的交付")
        expect(self.rows).to_have_count(0)
        self.search.press("Enter")
        expect(self.search).to_be_visible()
        self.search.press("Escape")
        expect(self.search).not_to_be_visible()
        expect(self.rows).to_have_count(0)

    def test_merged_questions_arriving_after_snapshot_remain_searchable(self):
        self.find("加印场刊")
        expect(self.rows).to_have_count(0)
        for rid, body in [("r5","加印场刊"), ("r6","再加一张海报")]:
            self.seq += 1
            self.queue.append(dict(seq=self.seq, kind="user", request_id=rid, text=body))
        self.seq += 1
        answer = dict(task_id="task-0002", round=1, request_ids=["r5","r6"], text="已补充",
                      execution=dict(runtime="pi"), ok=True)
        self.queue.append(dict(seq=self.seq, kind="delivery", text=json.dumps(answer)))
        expect(self.rows).to_have_count(1)
        self.search.press("Enter")
        expect(self.loc(".msg-user.is-located")).to_have_attribute("data-request-id", "r5")
        self.seq += 1
        self.queue.append(dict(seq=self.seq, kind="stream_clear", text=""))
        expect(self.loc(".router-delivery")).to_have_count(0)
        self.find("加印场刊")
        self.search.press("Enter")
        expect(self.loc(".msg-user.is-located")).to_have_attribute("data-request-id", "r5")
        expect(self.loc('.msg-user[data-request-id="r6"]')).to_be_visible()
