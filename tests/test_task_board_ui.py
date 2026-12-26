"""Exercise the desktop task board with intercepted, synthetic task snapshots."""
import unittest

from playwright.sync_api import expect

import test_inbox_focus_ui as fixture


class TaskBoardTests(unittest.TestCase):
    def setUp(self):
        self.page, self.errors, self.posts, _ = fixture.InboxPreviewTests.open_inbox(
            self, lambda q: dict(candidates=[]), desktop=True)
        self.page.set_viewport_size({"width": 1460, "height": 860})
        self.tasks = [
            dict(id="task-0001", runtime="pi", state="waiting", text="导出名单",
                 question="包含候补吗？", needs_decision=True),
            dict(id="task-0002", runtime="codex", state="running", text="同步数据"),
            dict(id="task-0003", runtime="codex", state="completed", text="支付回调",
                 attention="待复核", source_type="github", model="demo/pro", tier="pro", round=3),
            dict(id="task-0004", runtime="opencode", state="failed", text="导出离线表格", error="文件不存在"),
            dict(id="task-0005", runtime="codex", state="completed", text="支付重试", round=2),
            dict(id="task-0006", runtime="codex", state="completed", text="照片压缩"),
            dict(id="task-0007", runtime="pi", state="completed", text="支付日志"),
            dict(id="task-0008", runtime="codex", state="completed", text="支付日报", archived=True),
            dict(id="task-0009", runtime="antigravity", state="running", text="读取报名表",
                 routing_mode="runtime_default", round=1, tier="standard", model="native/default",
                 permission=dict(id="p1", round=1, tool="read", detail="读取报名表.csv")),
            dict(id="task-0010", runtime="codex", state="completed", text="支付测试", reporting=True),
        ]
        self.page.route("**/api/tasks.json*", lambda r: r.fulfill(json={"tasks": self.tasks}))
        self.page.reload()
        self.loc = self.page.locator
        self.page.click('[data-view="board"]')
        expect(self.loc(".b-card")).to_have_count(9)

    def tearDown(self):
        self.assertEqual(self.errors, [])
        self.assertNotIn("/api/send", [path for path, _ in self.posts])

    def card(self, number):
        return self.loc(f'.b-card[data-id="task-{number:04d}"]')

    def select(self, label):
        self.loc("#board-filters").get_by_role("button", name=label, exact=True).click()

    def test_lanes_review_permissions_and_native_models(self):
        expect(self.loc(".board-col-cnt")).to_have_text(["2", "2", "1", "1", "3"])
        expect(self.card(10).locator(".b-action")).to_be_disabled()
        self.select("需要我")
        expect(self.loc(".b-status")).to_have_text(["等你答复", "待授权", "待核对"])
        expect(self.card(1)).to_contain_text("包含候补吗？")
        expect(self.card(9)).to_contain_text("读取报名表.csv")
        expect(self.card(9).locator(".b-tier-pill")).to_have_count(0)
        expect(self.card(3).locator(".b-tier-pill")).to_have_text("L3")
        expect(self.card(3).get_by_role("img", name="GitHub")).to_be_visible()
        expect(self.loc("#board-archive")).to_be_disabled()
        self.select("未完成")
        expect(self.loc(".b-card")).to_contain_text("文件不存在")

    def test_batch_archives_only_visible_finished_rounds(self):
        def archive(route):
            self.tasks[4]["archived"] = True
            route.fulfill(json={"ok": True, "archived_ids": ["task-0005"], "count": 1})

        self.page.route("**/api/tasks/archive-completed", archive)
        self.loc("#ws-board-agent").select_option("codex")
        self.loc("#ws-board-search").fill("支付")
        expect(self.loc(".b-card-id")).to_have_text(["FA-010", "FA-003", "FA-005"])
        with self.page.expect_request("**/api/tasks/archive-completed") as sent:
            self.page.click("#board-archive")
        self.assertEqual(sent.value.post_data_json, {"rounds": {"task-0005": 2}})
        expect(self.loc(".b-card-id")).to_have_text(["FA-010", "FA-003"])
        expect(self.loc("#board-archive")).to_be_disabled()
        expect(self.loc("#board-view")).to_be_visible()

    def test_single_archive_and_restore_do_not_open_task(self):
        task = self.tasks[4]

        def archive(route):
            task["archived"] = route.request.post_data_json["archived"]
            route.fulfill(json={"ok": True, "task": task})

        url = "**/api/tasks/task-0005/archive"
        self.page.route(url, archive)
        for label, flag in [("已完成", True), ("已归档", False)]:
            self.select(label)
            with self.page.expect_request(url) as sent:
                self.card(5).locator(".b-action").click()
            self.assertEqual(sent.value.post_data_json, {"archived": flag})
            expect(self.card(5)).to_have_count(0)
            expect(self.loc("#board-view")).to_be_visible()
        self.select("全部")
        expect(self.card(5)).to_be_visible()

    def test_stop_only_targets_running_task_and_stays_on_board(self):
        def stop(route):
            self.tasks[1]["state"] = "stopped"
            route.fulfill(json={"ok": True, "state": "stopped"})

        self.page.route("**/api/cmd", stop)
        self.select("进行中")
        with self.page.expect_request("**/api/cmd") as sent:
            self.card(2).get_by_role("button", name="停止任务 task-0002").click()
        self.assertEqual(sent.value.post_data_json, {"type": "stop", "task_id": "task-0002"})
        expect(self.card(2)).to_have_count(0)
        expect(self.loc("#board-view")).to_be_visible()
        expect(self.loc("#task-focus-bar")).to_be_hidden()

    def test_board_shortcuts_archive_and_return_to_composer(self):
        expect(self.loc(".sec.tasks")).to_be_hidden()
        expect(self.loc("#board-archive-count")).to_have_text("1")
        self.page.keyboard.press("Meta+f")
        expect(self.loc("#ws-board-search")).to_be_focused()
        self.loc("#ws-board-search").fill("FA-005")
        expect(self.loc(".b-card")).to_have_count(1)
        self.loc("#ws-board-agent").select_option("pi")
        expect(self.loc("#board-summary")).to_have_text("没有符合条件的任务")
        self.page.click("#board-show-archived")
        expect(self.loc(".b-card-id")).to_have_text("FA-008")
        expect(self.loc("#board-archive")).to_be_disabled()
        self.page.click("#board-new")
        expect(self.loc("#composer-box textarea")).to_be_focused()
        expect(self.loc(".sec.tasks")).to_be_visible()
        expect(self.loc("#board-actions")).to_be_hidden()

    def test_board_switches_agent_without_opening_the_task(self):
        agents = [dict(id=name, name=name, kind="agent", available=True, ready=True, status="ready")
                  for name in ("pi", "codex")]
        self.page.route("**/api/runtimes", lambda r: r.fulfill(json=dict(runtimes=agents, summary={})))
        self.page.route("**/api/runtime-policy", lambda r: r.fulfill(json=dict(
            defaultRuntime="pi", allowed=["pi", "codex"], order=["pi", "codex"], supported=["pi", "codex"],
            revision=1, nativeOnly=[], profiles=[], mcp={}, native={}, protocols={})))
        self.page.reload()
        expect(self.loc("#manual-runtime")).to_have_attribute("data-agent", "pi")
        self.page.click('[data-view="board"]')
        self.card(5).locator(".b-agent").click()
        with self.page.expect_request("**/api/cmd") as sent:
            target = self.loc("#agent-switch-menu .agent-pop-opt").filter(has_text="Pi")
            target.click()
        body = sent.value.post_data_json
        self.assertEqual((body["type"], body["task_id"], body["runtime"]), ("switch_runtime", "task-0005", "pi"))
        expect(self.loc("#board-view")).to_be_visible()

    def test_agent_label_tracks_the_native_filter_even_in_narrow_windows(self):
        control = self.page.get_by_role("combobox", name="筛选 Agent")
        label = self.loc(".board-agent-name")
        for width in (1467, 920, 760):
            self.page.set_viewport_size(dict(width=width, height=830))
            for value, text in (("", "全部 Agent"), ("antigravity", "Antigravity"), ("codex", "Codex")):
                control.select_option(value)
                expect(label).to_have_text(text)
                expect(label).to_be_visible()
                self.assertTrue(label.evaluate("el => el.scrollWidth <= el.clientWidth"))
                self.assertTrue(control.evaluate("""el => {
                    const {left, top, width, height} = el.getBoundingClientRect();
                    return document.elementFromPoint(left + width/2, top + height/2) === el;
                }"""))
        self.page.click("#board-show-archived")
        expect(label).to_have_text("全部 Agent")
        expect(control).to_have_value("")

    def test_sparse_lanes_stay_compact_and_markdown_previews_are_plain(self):
        self.tasks = [self.tasks[i] for i in (3, 4, 5)]
        self.tasks[1].update(text="**核对订单**", result=(
            "**核对结果**\n> 已核对 `order_id`。\n> 1. [记录](https://example.org/)一致。"))
        self.page.reload()
        self.page.click('[data-view="board"]')
        expect(self.loc(".board-col")).to_have_count(2)
        expect(self.card(5).locator(".b-card-title")).to_have_text("核对订单")
        expect(self.card(5).locator(".b-excerpt")).to_have_text("核对结果 已核对 order_id。 记录一致。")
        expect(self.card(5).locator(".b-excerpt a")).to_have_count(0)
        for state in ("全部", "已完成"):
            self.select(state)
            width = self.card(5).bounding_box()["width"]
            self.assertGreater(width, 260)
            self.assertLess(width, 300)
        self.page.click("#ws-list")
        self.assertGreater(self.card(5).bounding_box()["width"], 900)

    def test_default_ink_style_respects_saved_theme_and_sidebar_selection(self):
        expect(self.loc("#window")).to_have_attribute("data-rail-theme", "warm")
        expect(self.loc('[data-view="board"]')).to_have_css("border-radius", "7px")
        expect(self.loc('[data-view="board"]')).to_have_attribute("aria-current", "page")
        self.page.evaluate("localStorage.setItem('fa.rail.theme.v1', 'studio')")
        self.page.reload()
        expect(self.loc("#window")).to_have_attribute("data-rail-theme", "studio")
        self.page.click("#ws-theme")
        self.page.reload()
        expect(self.loc("#window")).to_have_attribute("data-rail-theme", "dark")
        self.page.click("#ws-theme")
        expect(self.loc("#window")).to_have_attribute("data-rail-theme", "studio")
