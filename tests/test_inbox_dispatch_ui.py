"""Only synthetic tasks and intercepted desktop API calls are used here."""
import unittest

from playwright.sync_api import expect

import test_inbox_focus_ui as fixture


class InboxNavigationTests(unittest.TestCase):
    def setUp(self):
        self.tasks = [dict(id="task-0010", text="任务 A", runtime="pi", state="waiting",
                           needs_decision=True, question="确认范围？")]
        self.page, self.errors, _, _ = fixture.InboxPreviewTests.open_inbox(
            self, self.candidates, desktop=True)
        self.page.route("**/api/tasks.json", lambda r: r.fulfill(json={"tasks": self.tasks}))
        self.page.reload()
        self.loc = self.page.locator
        expect(self.loc('#task-list [data-id="task-0010"]')).to_be_visible()
        self.composer = self.loc("#composer-box textarea")
        self.execute = self.loc(".ib-card:visible .ib-ok")

    @staticmethod
    def candidates(query):
        rows = [dict(id=12, text="任务 B", source="local_inbox", sender="示例", direct=True,
                     status="pending", priority="normal")]
        return dict(counts={"pending": 1, "all": 1}, priorityCounts={"normal": 1, "all": 1},
                    candidates=[] if query.get("summary") else rows)

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def start_from_workbench(self):
        self.page.click("#ws-workbench")
        expect(self.loc("#task-focus-id")).to_have_text("task-0010")
        self.composer.fill("给 A 的答复")
        self.page.click('[data-view="inbox"]')
        expect(self.execute).to_be_visible()

    def hold_dispatch(self):
        pending = []
        self.page.route("**/api/inbox/candidates/12/execute", lambda r: pending.append(r))
        with self.page.expect_request("**/api/inbox/candidates/12/execute"):
            self.execute.click()
        expect(self.execute).to_be_disabled()
        return pending[0]

    def test_dispatch_uses_receipt_task_and_keeps_previous_draft_separate(self):
        self.start_from_workbench()
        request = self.hold_dispatch()
        expect(self.execute).to_have_text("派发中…")
        expect(self.loc(".ib-card:visible .ib-acts .ib-no")).to_be_disabled()
        self.tasks.append(dict(id="task-0011", text="任务 B", runtime="codex", state="running"))
        request.fulfill(json=dict(ok=True, action="created", task_id="task-0011"))
        expect(self.loc("#task-focus-id")).to_have_text("task-0011")
        expect(self.loc("#followup-name")).to_have_text("task-0011")
        expect(self.composer).to_have_value("")
        self.composer.fill("给 B 的说明")
        with self.page.expect_request("**/api/send") as sent:
            self.page.click(".send")
        self.assertEqual(sent.value.post_data_json["task_id"], "task-0011")
        self.page.click('#task-list [data-id="task-0010"]')
        expect(self.composer).to_have_value("给 A 的答复")

    def test_failed_dispatch_after_inbox_refresh_preserves_note_and_enables_retry(self):
        self.start_from_workbench()
        self.page.click(".ib-card:visible .ib-note-trigger")
        note = self.loc(".ib-card:visible .ib-note-box input")
        note.fill("仅起草")
        request = self.hold_dispatch()
        self.page.evaluate("window.__loadUnifiedInbox()")
        expect(self.execute).to_be_disabled()
        request.fulfill(status=409, json=dict(ok=False, error="暂时无法执行"))
        expect(self.execute).to_be_enabled()
        expect(self.execute).to_have_text("执行")
        expect(note).to_be_editable()
        expect(note).to_have_value("仅起草")

    def test_missing_task_does_not_bind_an_unrelated_follow_up(self):
        self.start_from_workbench()
        self.page.route("**/api/inbox/candidates/12/execute",
                        lambda r: r.fulfill(json=dict(ok=True, action="attached", task_id="task-0004")))
        self.execute.click()
        expect(self.loc("#inbox-view")).to_be_hidden()
        expect(self.loc("#task-focus-bar")).to_be_hidden()
        expect(self.loc("#followup-chip")).to_be_hidden()
        expect(self.composer).to_have_value("")

    def test_late_receipt_does_not_change_the_view_after_navigation(self):
        self.start_from_workbench()
        request = self.hold_dispatch()
        self.page.click('[data-view="board"]')
        self.tasks.append(dict(id="task-0011", text="任务 B", runtime="codex", state="running"))
        with self.page.expect_response("**/api/inbox/candidates?*"):
            request.fulfill(json=dict(ok=True, action="attached", task_id="task-0011"))
        expect(self.loc("#board-view")).to_be_visible()
        expect(self.loc('.b-card[data-id="task-0011"]')).to_be_visible()

    def test_weekly_report_links_to_pending_question_and_recovers_draft(self):
        self.page.route("**/api/desk", lambda r: r.fulfill(json=dict(
            prefs={}, days=[], week="2025-01-06", next=[dict(text="核对草稿")])))
        self.start_from_workbench()
        self.page.click("#desk-open")
        report = self.loc("#fa-desk")
        expect(report).to_contain_text("等你答复")
        report.get_by_role("button", name="周报").click()
        expect(report).to_contain_text("核对草稿")
        report.locator("button.report-task").click()
        expect(report).to_be_hidden()
        expect(self.composer).to_be_visible()
        expect(self.composer).to_have_value("给 A 的答复")

    def test_board_focus_stays_on_task_but_not_a_changed_action(self):
        self.page.click('[data-view="board"]')
        item = self.loc('.b-card[data-id="task-0010"]')
        item.locator(".b-open").focus()
        self.tasks[0].update(state="running", needs_decision=False)
        expect(item.locator(".b-status")).to_have_text("进行中")
        expect(item.locator(".b-open")).to_be_focused()
        item.locator(".b-action").focus()
        self.tasks[0].update(state="completed")
        expect(item.locator(".b-action")).to_have_attribute("title", "归档任务")
        expect(item.locator(".b-open")).to_be_focused()
