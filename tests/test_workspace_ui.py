"""Cross-view desktop interactions. Use intercepted responses, never a live inbox or Agent."""
import unittest

from playwright.sync_api import expect

import test_inbox_focus_ui as fixture


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tasks = [
            dict(id="task-0031", state="waiting", runtime="pi", text="核对摄影课名单",
                 needs_decision=True, question="要包含候补吗？"),
            dict(id="task-0032", state="completed", runtime="codex", text="整理报名页修改记录"),
            dict(id="task-0033", state="completed", runtime="pi", text="归档文档", archived=True),
        ]
        self.page, self.errors, self.posts, _ = fixture.InboxPreviewTests.open_inbox(
            self, self.inbox, desktop=True)
        self.page.route("**/api/tasks.json", lambda r: r.fulfill(json={"tasks": self.tasks}))
        self.page.reload()
        self.loc = self.page.locator
        self.click = self.page.click
        expect(self.loc("#task-list .task")).to_have_count(2)

    @staticmethod
    def inbox(query):
        rows = [dict(id=n, source="local_inbox", groupName="摄影社", senderName="林夏",
                     text=f"报名表第 {n} 版", status="pending", priority="normal")
                for n in (1, 2)]
        rows[0]["attachments"] = [dict(type="document", name="摄影课报名信息核对表" * 4,
                                       url="https://example.invalid/booking")]
        return dict(sources={"local_inbox": {"enabled": True, "dshConnected": True}},
                    counts={"all": 2, "pending": 2}, sourceCounts={"all": 2, "local_inbox": 2},
                    priorityCounts={"all": 2, "normal": 2}, filteredCount=2,
                    candidates=[] if query.get("summary") else rows)

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def test_workbench_preserves_independent_drafts_and_last_task(self):
        box = self.loc("#composer-box textarea")
        box.fill("工作流草稿")
        self.click("#ws-workbench")
        expect(self.loc("#task-focus-id")).to_have_text("task-0031")
        expect(self.loc("#ws-workbench")).to_have_attribute("aria-current", "page")
        expect(self.loc("#runtime-bar")).to_be_hidden()
        box.fill("暂不包含候补")
        self.click("#btn-enter-minimal")
        expect(self.loc("#task-focus-exit")).to_be_visible()
        expect(box).to_have_value("暂不包含候补")
        self.click("#sh-exit-minimal")
        self.click("#ws-new")
        expect(box).to_have_value("工作流草稿")
        self.click("#ws-workbench")
        expect(box).to_have_value("暂不包含候补")
        self.click('#task-list [data-id="task-0032"]')
        self.click('[data-view="stream"]')
        expect(self.loc("#task-focus-bar")).to_be_hidden()
        self.click("#ws-workbench")
        expect(self.loc("#task-focus-id")).to_have_text("task-0032")
        self.assertFalse(any(path == "/api/send" for path, _ in self.posts))

    def test_board_filters_and_rail_disclosure_work_without_changing_tasks(self):
        self.click('[data-group="decision"]')
        expect(self.loc('#task-list [data-id="task-0031"]')).to_have_count(0)
        self.click(".sec.tasks .chev")
        expect(self.loc("#task-list")).to_be_hidden()
        self.loc("#search-input").fill("摄影课")
        expect(self.loc('#task-list [data-id="task-0031"] .task-title')).to_be_visible()
        self.click('[data-view="board"]')
        expect(self.loc(".b-card")).to_have_count(2)
        expect(self.loc("#board-view")).to_have_attribute("data-layout", "columns")
        self.click("#ws-list")
        expect(self.loc("#board-view")).to_have_attribute("data-layout", "list")
        self.click("#ws-columns")
        expect(self.loc("#board-view")).to_have_attribute("data-layout", "columns")
        self.click('#board-filters [value="completed"]')
        expect(self.loc(".b-card")).to_contain_text("整理报名页修改记录")
        self.page.set_viewport_size(dict(width=920, height=720))
        expect(self.loc("#ws-board-state")).to_be_visible()
        expect(self.loc("#ws-board-state")).to_have_value("completed")
        expect(self.loc("#ws-board-state")).to_have_css("appearance", "none")
        self.assertEqual(self.loc("#ws-board-state").bounding_box()["height"],
                         self.loc(".ws-board-tools label").bounding_box()["height"])
        self.loc("#ws-board-state").select_option("waiting")
        expect(self.loc(".b-card")).to_contain_text("包含候补")
        self.loc("#ws-board-state").select_option("archived")
        expect(self.loc(".b-card")).to_contain_text("归档文档")
        self.loc("#ws-board-state").select_option("all")
        self.page.set_viewport_size(dict(width=1200, height=800))
        expect(self.loc('#board-filters [value="all"]')).to_have_attribute("aria-pressed", "true")
        self.loc("#ws-board-search").fill("codex")
        self.click("#ws-list")
        self.click(".b-card")
        expect(self.loc("#task-focus-id")).to_have_text("task-0032")

    def test_reading_pane_key_navigation_and_source_config(self):
        def rail_positions():
            return [self.loc(s).bounding_box()["y"] for s in
                    ("#search-input", "#task-list", ".ws-rail-heading:visible")]

        before = rail_positions()
        self.click('[data-view="inbox"]')
        expect(self.loc('#rail-home #inbox-source-tabs')).to_be_visible()
        self.assertEqual(before, rail_positions())
        self.loc(".ib-index-row").first.press("ArrowDown")
        expect(self.loc(".ib-card:visible")).to_have_attribute("data-cand-id", "2")
        self.click(".ib-card:visible .ib-note-trigger")
        self.loc(".ib-card:visible .ib-note-box input").fill("仅核对")
        self.loc(".ib-index-row").first.click()
        self.loc(".ib-index-row").last.click()
        expect(self.loc(".ib-card:visible .ib-note-box input")).to_have_value("仅核对")
        self.click("#ws-config")
        expect(self.loc('#settings-view [data-page="triggers"]:visible, #settings-view .settings-page:visible').first).to_be_visible()
        self.page.keyboard.press("Escape")
        expect(self.loc("#inbox-view")).to_be_visible()
        expect(self.loc(".ib-card:visible .ib-note-box input")).to_have_value("仅核对")
        self.assertFalse(any(path.endswith("/execute") for path, _ in self.posts))

    def test_inbox_stays_side_by_side_with_preview_open(self):
        self.page.emulate_media(reduced_motion="reduce")
        self.page.set_viewport_size(dict(width=1467, height=880))
        self.click('[data-view="inbox"]')
        rows = self.loc(".ib-index-row")
        expect(rows).to_have_count(2)
        self.click(".ib-card:visible .ib-note-trigger")
        draft = self.loc(".ib-card:visible .ib-note-box input")
        draft.fill("先核对时间")
        self.click(".ib-card:visible .ib-att-chip")
        expect(self.loc("#panel-url-input")).to_have_value("https://example.invalid/booking")
        for width in (1467, 1200, 920):
            with self.subTest(width=width):
                self.page.set_viewport_size(dict(width=width, height=760))
                expect(self.loc("#panel")).to_be_in_viewport()
                view = self.loc("#inbox-view")
                index = view.locator(".subview-scroll").bounding_box()
                reader = view.locator("#inbox-full-list").bounding_box()
                self.assertAlmostEqual(index["x"] + index["width"], reader["x"], delta=1)
                self.assertAlmostEqual(index["y"], reader["y"], delta=1)
                self.assertAlmostEqual(reader["height"], view.bounding_box()["height"], delta=1)
                for selector in (".subview-scroll", ".ib-card:visible", ".ib-acts:visible", ".ib-note-box:visible"):
                    self.assertTrue(view.locator(selector).evaluate("e => e.scrollWidth <= e.clientWidth + 1"), selector)
                expect(draft).to_have_value("先核对时间")
                expect(view.locator(".ib-ok:visible")).to_be_in_viewport()
        rows.last.click()
        expect(self.loc(".ib-card:visible")).to_have_attribute("data-cand-id", "2")
        self.click("#toggle-panel")
        rows.first.click()
        expect(draft).to_have_value("先核对时间")

    def test_preview_respects_manual_sidebar_and_layout_at_small_widths(self):
        self.page.set_viewport_size(dict(width=920, height=720))
        self.click("#toggle-panel")
        expect(self.loc("#window.sidebar-collapsed")).to_have_count(1)
        self.page.wait_for_function("document.querySelector('.main').clientWidth > 390")
        self.click("#toggle-panel")
        expect(self.loc("#window.sidebar-collapsed")).to_have_count(0)
        self.click("#toggle-sidebar")
        self.click("#toggle-panel")
        self.click("#toggle-panel")
        expect(self.loc("#window.sidebar-collapsed")).to_have_count(1)
        self.click("#toggle-sidebar")
        self.click("#ws-theme")
        expect(self.loc("#window")).to_have_attribute("data-rail-theme", "dark")
        self.page.reload()
        expect(self.loc("#window")).to_have_attribute("data-rail-theme", "dark")
        self.click("#ws-schedule")
        expect(self.loc('.snav[data-page="automations"]')).to_have_class("snav is-active")

    def test_settings_dialog_preserves_active_view_focus_and_draft(self):
        box = self.loc("#composer-box textarea")
        box.fill("工作流中写了一半")
        self.click("#open-settings")
        sheet = self.loc("#settings-view")
        expect(sheet).to_be_visible()
        self.assertTrue(sheet.evaluate("el => el.matches(':modal')"))
        self.assertLess(sheet.bounding_box()["width"], self.page.viewport_size["width"])
        expect(self.loc("#prefs-title")).to_have_text("外观与工作区")
        expect(self.loc("#chat-view")).to_be_visible()
        expect(self.loc("#rail-home")).to_be_visible()
        self.click('[data-prefs-page="automations"]')
        expect(self.loc("#prefs-title")).to_have_text("定时自动化")
        self.page.mouse.click(35, 100)
        expect(sheet).to_be_hidden()
        expect(self.loc("#open-settings")).to_be_focused()
        expect(box).to_have_value("工作流中写了一半")
        self.page.keyboard.press("Meta+,")
        self.click('[data-prefs-page="triggers"]')
        self.click('.js-config[data-config="feishu"]:visible')
        expect(self.loc("#trigger-drawer")).to_be_visible()
        for control in ("#drawer-close", "#drawer-save"):
            expect(self.loc(control)).to_be_in_viewport(ratio=1)
        self.page.keyboard.press("Escape")
        expect(self.loc("#trigger-drawer")).to_be_hidden()
        expect(sheet).to_be_visible()
        self.page.keyboard.press("Escape")
        expect(sheet).to_be_hidden()
        expect(box).to_have_value("工作流中写了一半")

    def test_footer_shortcuts_work_when_switching_modes(self):
        expect(self.loc(".rail-foot #btn-enter-minimal + #ws-theme")).to_be_visible()
        self.page.keyboard.press("Meta+Shift+m")
        expect(self.loc("#sh-exit-minimal")).to_be_visible()
        self.page.keyboard.press("Meta+Shift+m")
        expect(self.loc(".rail-foot #btn-enter-minimal")).to_be_visible()
        self.click("#toggle-sidebar")
        expect(self.loc(".main-head #btn-enter-minimal")).to_be_visible()
        self.page.keyboard.press("Meta+,")
        self.click("#back-home")
        expect(self.loc(".main-head #btn-enter-minimal")).to_be_visible()

    def test_default_workspace_is_only_used_for_new_conversations(self):
        repo = "/tmp/example-studio"
        workspaces = [dict(path=repo, name="Studio")]
        self.page.route("**/api/workspaces", lambda r: r.fulfill(json=dict(workspaces=workspaces)))
        self.click("#open-settings")
        self.loc("#prefs-workspace").select_option(repo)
        self.click("#back-home")
        self.page.reload()
        expect(self.loc("#prefs-workspace")).to_have_value(repo)

        def send(text):
            self.loc("#composer-box textarea").fill(text)
            with self.page.expect_request("**/api/send") as sent:
                self.click(".send")
            return sent.value.post_data_json

        self.assertEqual(send("确认课程时间")["workspace"], repo)
        self.click('#task-list [data-id="task-0032"]')
        reply = send("继续核对原来的修改")
        self.assertEqual(reply["task_id"], "task-0032")
        self.assertNotIn("workspace", reply)
        workspaces.clear()
        self.click("#open-settings")
        expect(self.loc("#prefs-workspace")).to_have_value("")
        expect(self.loc("#prefs-workspace-note")).to_contain_text("原目录不可用")

    def test_compact_tier_picker_keyboard_and_settings(self):
        trigger = self.loc("#tier-btn")
        menu = self.page.get_by_role("menu", name="选择执行档位")
        options = menu.get_by_role("menuitemradio")
        trigger.press("ArrowDown")
        expect(options).to_have_text(["自动", "L1 轻量", "L2 标准", "L3 强力", "L4 旗舰"])
        self.assertEqual(options.evaluate_all(
            "items => items.map(item => item.querySelector('use').getAttribute('href'))"),
            ["#i-audio-lines", "#i-feather", "#i-box", "#i-layers", "#i-orbit"])
        expect(options.first).to_be_focused()
        self.page.keyboard.press("ArrowDown")
        self.page.keyboard.press("Enter")
        expect(trigger).to_be_focused()
        expect(trigger).to_have_text("L1 轻量")
        expect(trigger).to_have_attribute("aria-expanded", "false")
        self.page.reload()
        trigger.click()
        expect(menu.locator('[aria-checked="true"]')).to_have_text("L1 轻量")
        expect(menu.locator(".tier-opt-check:visible")).to_have_count(1)
        self.page.keyboard.press("Home")
        self.page.keyboard.press("Escape")
        expect(menu).to_be_hidden()
        expect(trigger).to_have_text("L1 轻量")
        trigger.click()
        self.click("#composer-box textarea")
        expect(menu).to_be_hidden()
        trigger.click()
        menu.get_by_role("menuitem", name="管理档位").click()
        expect(self.loc("#settings-view .snav[data-page=tiers]")).to_have_attribute("aria-current", "page")
        expect(self.loc(".tier-card.is-active")).to_have_attribute("data-tier-card", "fast")
